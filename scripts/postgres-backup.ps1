[CmdletBinding(DefaultParameterSetName = 'Backup')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Backup')]
    [switch]$Backup,
    [Parameter(Mandatory, ParameterSetName = 'TestRestore')]
    [switch]$TestRestore,
    [Parameter(Mandatory)]
    [string]$ArchivePath,
    [ValidatePattern('^[a-z0-9][a-z0-9_-]*$')]
    [string]$ProjectName
)

$ErrorActionPreference = 'Stop'
$repository = Split-Path -Parent $PSScriptRoot
$compose = @('compose', '--project-directory', $repository)
if ($ProjectName) {
    $compose += @('--project-name', $ProjectName)
}
$archive = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ArchivePath)

function Invoke-Docker {
    & docker @args
    if ($LASTEXITCODE -ne 0) {
        throw "Docker command failed with exit code $LASTEXITCODE ($($args[0]))."
    }
}

if ($Backup) {
    $folder = Split-Path -Parent $archive
    if (-not (Test-Path -LiteralPath $folder -PathType Container)) {
        throw 'Create the backup directory before running this script.'
    }
    if (Test-Path -LiteralPath $archive) {
        throw 'The archive already exists. Choose a new filename.'
    }

    $id = [guid]::NewGuid().ToString('N')
    $remote = "/tmp/bosogo-$id.dump"
    $partial = "$archive.$id.partial"
    try {
        $started = [datetime]::UtcNow
        Invoke-Docker @compose exec -T db sh -ec 'umask 077; exec pg_dump --username=$POSTGRES_USER --dbname=$POSTGRES_DB --format=custom --file=$1' sh $remote
        $dumpFinished = [datetime]::UtcNow
        Invoke-Docker @compose exec -T db sh -ec 'pg_restore --list $1 >/dev/null' sh $remote
        Invoke-Docker @compose cp "db:$remote" $partial
        [IO.File]::Move($partial, $archive)
        [pscustomobject]@{
            Archive = $archive
            Bytes = (Get-Item -LiteralPath $archive).Length
            SHA256 = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
            SnapshotWindowStartUtc = $started.ToString('o')
            SnapshotWindowEndUtc = $dumpFinished.ToString('o')
        }
    }
    finally {
        & docker @compose exec -T db rm -f -- $remote | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Could not remove the temporary archive $remote from the db container."
        }
        if (Test-Path -LiteralPath $partial -PathType Leaf) {
            Remove-Item -LiteralPath $partial
        }
    }
    return
}

if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
    throw 'The archive was not found.'
}

$image = Invoke-Docker @compose config --images db
if (@($image).Count -ne 1) {
    throw 'Could not determine the PostgreSQL image from Compose.'
}

$name = 'bosogo-restore-' + [guid]::NewGuid().ToString('N')
$restoreContainer = $null
$total = [Diagnostics.Stopwatch]::StartNew()
try {
    $restoreContainer = Invoke-Docker run --detach --name $name --network none -e POSTGRES_DB=bosogo_restore -e POSTGRES_HOST_AUTH_METHOD=trust $image
    do {
        # TCP on loopback waits for the final server, past the entrypoint's temporary socket.
        & docker exec $restoreContainer pg_isready -q -h 127.0.0.1 -U postgres -d bosogo_restore
        if ($LASTEXITCODE -eq 0) {
            break
        }
        if ($total.Elapsed.TotalSeconds -ge 60) {
            throw 'The isolated PostgreSQL instance did not start within 60 seconds.'
        }
        Start-Sleep -Milliseconds 500
    } while ($true)

    Invoke-Docker cp $archive "${restoreContainer}:/tmp/restore.dump"
    $restore = [Diagnostics.Stopwatch]::StartNew()
    Invoke-Docker exec $restoreContainer pg_restore -U postgres -d bosogo_restore --no-owner --no-privileges --single-transaction --exit-on-error /tmp/restore.dump
    $restore.Stop()

    $sql = @'
CREATE FUNCTION pg_temp.bosogo_restore_metric(relation regclass, aggregate_sql text DEFAULT 'count(*)')
RETURNS jsonb LANGUAGE plpgsql AS $$
DECLARE
    result jsonb;
BEGIN
    IF relation IS NULL THEN
        RETURN NULL;
    END IF;
    EXECUTE format('SELECT to_jsonb(%s) FROM %s AS restored_row', aggregate_sql, relation) INTO result;
    RETURN result;
END;
$$;

SELECT json_build_object(
    'organizations', (SELECT count(*) FROM bookings_organization),
    'bookings', (SELECT count(*) FROM bookings_booking),
    'prepayments_som', (SELECT coalesce(sum(prepayment_amount), 0) FROM bookings_booking),
    'supplemental_payments', (SELECT count(*) FROM bookings_bookingpayment),
    'supplemental_payments_som', (SELECT coalesce(sum(amount), 0) FROM bookings_bookingpayment),
    'late_transfers', (SELECT count(*) FROM bookings_latetransfer),
    'late_transfers_som', (SELECT coalesce(sum(amount), 0) FROM bookings_latetransfer),
    'owner_memberships', (SELECT count(*) FROM bookings_membership WHERE role = 'owner'),
    'manager_memberships', (SELECT count(*) FROM bookings_membership WHERE role = 'manager'),
    'cleaner_memberships', (SELECT count(*) FROM bookings_membership WHERE role = 'cleaner'),
    'incident_photos', (SELECT count(*) FROM bookings_cleaningincident),
    'incident_photo_sha256', (
        SELECT encode(sha256(convert_to(
            coalesce(string_agg(encode(sha256(photo), 'hex'), ',' ORDER BY id), ''), 'UTF8'
        )), 'hex') FROM bookings_cleaningincident
    ),
    'promise_engine', json_build_object(
        'resources', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_resource')),
        'resource_reservations', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_resourcereservation')),
        'confirmed_resource_reservations', pg_temp.bosogo_restore_metric(
            to_regclass('public.bookings_resourcereservation'), $metric$count(*) FILTER (WHERE status = 'confirmed')$metric$
        ),
        'promises', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_promise')),
        'evidence_records', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_evidence')),
        'evidence_photos', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_evidence'), 'count(photo)'),
        'evidence_photo_sha256', pg_temp.bosogo_restore_metric(
            to_regclass('public.bookings_evidence'),
            $metric$encode(sha256(convert_to(
                coalesce(string_agg(encode(sha256(photo), 'hex'), ',' ORDER BY id), ''), 'UTF8'
            )), 'hex')$metric$
        ),
        'resource_incidents', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_incident')),
        'recovery_offers', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_recoveryoffer')),
        'accepted_recovery_offers', pg_temp.bosogo_restore_metric(
            to_regclass('public.bookings_recoveryoffer'), 'count(accepted_at)'
        ),
        'applied_recoveries', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_incidentrecovery')),
        'booking_terms_versions', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_bookingtermsversion')),
        'booking_terms_sha256', pg_temp.bosogo_restore_metric(
            to_regclass('public.bookings_bookingtermsversion'),
            $metric$encode(sha256(convert_to(
                coalesce(string_agg(encode(sha256(convert_to(to_jsonb(restored_row)::text, 'UTF8')), 'hex'), ',' ORDER BY id), ''),
                'UTF8'
            )), 'hex')$metric$
        ),
        'weather_snapshots', pg_temp.bosogo_restore_metric(to_regclass('public.bookings_weathersnapshot'))
    )
);
'@
    $verificationJson = & docker exec $restoreContainer psql -X -qAt -v ON_ERROR_STOP=1 -U postgres -d bosogo_restore -c $sql
    if ($LASTEXITCODE -ne 0) {
        throw 'Verification of the restored database failed.'
    }
    $total.Stop()
    [pscustomobject]@{
        Archive = $archive
        RestoreSeconds = [math]::Round($restore.Elapsed.TotalSeconds, 2)
        DrillSeconds = [math]::Round($total.Elapsed.TotalSeconds, 2)
        Verification = $verificationJson | ConvertFrom-Json
    }
}
finally {
    if ($restoreContainer) {
        & docker rm -f -v $restoreContainer | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Warning "Could not remove the isolated restore container $restoreContainer."
        }
    }
}
