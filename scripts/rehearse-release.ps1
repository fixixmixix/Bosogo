[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$PreviousRef,
    [string]$CandidateRef = 'HEAD'
)

$ErrorActionPreference = 'Stop'
$repository = Split-Path -Parent $PSScriptRoot
$previous = & git -C $repository rev-parse --verify --end-of-options "$PreviousRef^{commit}"
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the previous commit.' }
$candidate = & git -C $repository rev-parse --verify --end-of-options "$CandidateRef^{commit}"
if ($LASTEXITCODE -ne 0) { throw 'Could not resolve the candidate commit.' }
if ($previous -eq $candidate) { throw 'Choose different previous and candidate commits.' }

$project = 'bosogo-release-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$scratch = Join-Path $tempRoot $project
$previousImage = "${project}:previous"
$candidateImage = "${project}:candidate"
$composeFile = Join-Path $scratch 'compose.yaml'
$compose = @('compose', '--project-name', $project, '--project-directory', $scratch, '--file', $composeFile)
$priorImageOverride = [Environment]::GetEnvironmentVariable('BOSOGO_REHEARSAL_IMAGE', 'Process')
$stackCreated = $false
$scratchCreated = $false
$images = @()
$refundRequestKey = [guid]::NewGuid().ToString()

function Invoke-Docker {
    & docker @args
    if ($LASTEXITCODE -ne 0) {
        throw "Docker command failed with exit code $LASTEXITCODE ($($args[0]))."
    }
}

function Build-ReleaseImage([string]$Commit, [string]$Variant, [string]$Image) {
    $archive = Join-Path $scratch "$Variant.zip"
    $source = Join-Path $scratch $Variant
    & git -C $repository archive --format=zip "--output=$archive" $Commit
    if ($LASTEXITCODE -ne 0) { throw "Could not export the $Variant commit." }
    Expand-Archive -LiteralPath $archive -DestinationPath $source
    Invoke-Docker build --tag $Image $source
}

function Test-Release([string]$Phase, [switch]$KeepRefund) {
    $smoke = @'
import csv
from datetime import timedelta
from io import StringIO
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bookings.models import Booking, BookingPayment, Cottage, TelegramNotice
from bookings.notifications import current_notices

keep_refund = KEEP_REFUND and hasattr(BookingPayment, "kind")
with transaction.atomic():
    cottage = Cottage.objects.get(slug="chon-kemin")
    owner = get_user_model().objects.get(username="bosogo-owner")
    assert Booking.objects.filter(cottage=cottage, status=Booking.Status.CONFIRMED).exists()
    client = Client(HTTP_HOST="127.0.0.1")
    client.force_login(owner)
    assert client.get(reverse("owner_calendar")).status_code == 200
    guest = Client(HTTP_HOST="127.0.0.1")
    storefront = reverse("storefront", args=[cottage.slug])
    checks_instructions = hasattr(Cottage, "prepayment_instructions")
    instructions = "Rehearsal payment instructions"
    if checks_instructions:
        previous_instructions, previous_demo_flag = cottage.prepayment_instructions, cottage.is_demo
        cottage.prepayment_instructions = instructions
        cottage.is_demo = False
        cottage.save(update_fields=["prepayment_instructions", "is_demo"])
    storefront_page = guest.get(storefront)
    assert storefront_page.status_code == 200
    if checks_instructions:
        assert instructions.encode() not in storefront_page.content
    arrival = timezone.localdate() + timedelta(days=4 if keep_refund else 2)
    request_key = UUID("REFUND_REQUEST_KEY") if keep_refund else uuid4()
    receipt = guest.post(storefront, {
        "check_in": arrival, "check_out": arrival + timedelta(days=1), "request_key": request_key,
        "guest_name": "Release rehearsal", "guest_phone": "+0000000000",
    })
    assert receipt.status_code == 303, receipt.status_code
    hold_page = guest.get(receipt["Location"])
    assert hold_page.status_code == 200
    if checks_instructions:
        assert instructions.encode() in hold_page.content
    booking = Booking.objects.get(cottage=cottage, request_key=request_key)
    response = client.post(reverse("owner_booking", args=[booking.reference]), {"amount": 1000})
    assert response.status_code == 302, response.status_code
    booking.refresh_from_db()
    assert booking.status == Booking.Status.CONFIRMED
    if checks_instructions:
        assert instructions.encode() not in guest.get(receipt["Location"]).content
    if hasattr(BookingPayment, "kind"):
        refund_url = reverse("owner_refund_payment", args=[booking.reference])
        refund_data = {"amount": 300, "method": "transfer", "note": "Release rehearsal", "request_key": uuid4()}
        for _ in range(2):
            refund = client.post(refund_url, refund_data)
            assert refund.status_code == 302, refund.status_code
        assert booking.payments.count() == 1 and booking.amount_paid == 700
        export = client.get(reverse("owner_download_export", args=[cottage.organization_id, "payments"]))
        assert export.status_code == 200, export.status_code
        rows = csv.reader(StringIO(b"".join(export.streaming_content).decode("utf-8-sig")))
        next(rows)
        amounts = [
            int(amount) for _, reference, _, _, _, _, amount in rows if reference == str(booking.reference)
        ]
        assert sorted(amounts) == [-300, 1000], amounts
    current_notices(TelegramNotice.objects.all(), timezone.now()).count()
    if keep_refund and checks_instructions:
        cottage.prepayment_instructions, cottage.is_demo = previous_instructions, previous_demo_flag
        cottage.save(update_fields=["prepayment_instructions", "is_demo"])
    elif not keep_refund:
        transaction.set_rollback(True)
print("Storefront, HOLD, confirmation, calendar and Telegram outbox OK.")
if checks_instructions:
    print("Prepayment instructions are visible only during the HOLD.")
if hasattr(BookingPayment, "kind"):
    print("Refund retry, net payment and CSV verified.")
'@
    Write-Host "Checking $Phase"
    $keepRefundValue = if ($KeepRefund) { 'True' } else { 'False' }
    $smoke = $smoke.Replace('KEEP_REFUND', $keepRefundValue).Replace('REFUND_REQUEST_KEY', $refundRequestKey)
    # Pass ASCII only so Windows PowerShell cannot inject a BOM into the Python source.
    $payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($smoke))
    & docker @compose exec -T web python manage.py shell -c "exec(__import__('base64').b64decode('$payload'))"
    if ($LASTEXITCODE -ne 0) { throw "Smoke checks failed at $Phase." }
}

function Test-RecordedRefundRollback {
    $check = @'
import csv
from io import StringIO
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client
from django.urls import reverse

from bookings.models import Booking

booking = Booking.objects.select_related("cottage").filter(request_key=UUID("REFUND_REQUEST_KEY")).first()
if booking is None:
    print("not_applicable")
else:
    with transaction.atomic():
        owner = get_user_model().objects.get(username="bosogo-owner")
        client = Client(HTTP_HOST="127.0.0.1")
        client.force_login(owner)
        url = reverse("owner_download_export", args=[booking.cottage.organization_id, "payments"])
        export = client.get(url)
        assert export.status_code == 200, export.status_code
        rows = csv.reader(StringIO(b"".join(export.streaming_content).decode("utf-8-sig")))
        next(rows)
        amounts = sorted(int(row[-1]) for row in rows if row[1] == str(booking.reference))
        print("passed" if booking.amount_paid == 700 and amounts == [-300, 1000] else "blocked")
        transaction.set_rollback(True)
'@
    $check = $check.Replace('REFUND_REQUEST_KEY', $refundRequestKey)
    $payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($check))
    $output = Invoke-Docker @compose exec -T web python manage.py shell -c "exec(__import__('base64').b64decode('$payload'))"
    $result = $output | Select-Object -Last 1
    if ($result -notin @('not_applicable', 'passed', 'blocked')) {
        throw 'The recorded refund rollback check did not report a result.'
    }
    return $result
}

try {
    New-Item -ItemType Directory -Path $scratch -ErrorAction Stop | Out-Null
    $scratchCreated = $true
    Write-Host "Rehearsal $project. Previous $previous. Candidate $candidate."
    $postgres = Invoke-Docker compose --project-directory $repository --file (Join-Path $repository 'compose.yaml') config --images db
    if (@($postgres).Count -ne 1) { throw 'Could not determine the PostgreSQL image.' }
    @'
services:
  db:
    image: POSTGRES_IMAGE
    environment:
      POSTGRES_DB: bosogo
      POSTGRES_USER: bosogo
      POSTGRES_PASSWORD: rehearsal-db-password
    volumes:
      - rehearsal-data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U bosogo -d bosogo"]
      interval: 2s
      timeout: 3s
      retries: 20
  web:
    image: "${BOSOGO_REHEARSAL_IMAGE}"
    environment:
      POSTGRES_HOST: db
      POSTGRES_DB: bosogo
      POSTGRES_USER: bosogo
      POSTGRES_PASSWORD: rehearsal-db-password
      DJANGO_SECRET_KEY: rehearsal-secret-for-local-synthetic-data-only
      DJANGO_ALLOWED_HOSTS: "localhost,127.0.0.1"
      BOSOGO_DEMO_OWNER_PASSWORD: "LOCAL-ONLY-demo-password-4917"
    depends_on:
      db:
        condition: service_healthy
    healthcheck:
      test: ["CMD", "python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/healthz', timeout=3).close()"]
      interval: 2s
      timeout: 4s
      retries: 15
volumes:
  rehearsal-data:
networks:
  default:
    internal: true
'@.Replace('POSTGRES_IMAGE', $postgres) | Set-Content -LiteralPath $composeFile -Encoding UTF8
    Build-ReleaseImage $previous 'previous' $previousImage
    $images += $previousImage
    Build-ReleaseImage $candidate 'candidate' $candidateImage
    $images += $candidateImage

    $env:BOSOGO_REHEARSAL_IMAGE = $previousImage
    $stackCreated = $true
    Invoke-Docker @compose up -d --wait db
    Invoke-Docker @compose run --rm -T web python manage.py migrate --noinput
    Invoke-Docker @compose run --rm -T web python manage.py seed_demo
    Invoke-Docker @compose up -d --wait web
    Test-Release 'previous image on its schema'
    $checkBooking = "select count(*)::text || ':' || coalesce(string_agg(reference::text, ',' order by id), '') from bookings_booking where request_key <> '$refundRequestKey'::uuid"
    $before = Invoke-Docker @compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U bosogo -d bosogo -c $checkBooking

    $scripts = Join-Path $scratch 'scripts'
    New-Item -ItemType Directory -Path $scripts | Out-Null
    $backupScript = Join-Path $scripts 'postgres-backup.ps1'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'postgres-backup.ps1') -Destination $backupScript
    $dump = Join-Path $scratch 'pre-upgrade.dump'
    $backup = & $backupScript -Backup -ArchivePath $dump -ProjectName $project
    $restored = & $backupScript -TestRestore -ArchivePath $dump -ProjectName $project
    if ($restored.Verification.bookings -lt 1 -or $restored.Verification.bookings -ne [int]($before -split ':')[0]) {
        throw 'The restored booking count differs from the pre-upgrade database.'
    }

    $env:BOSOGO_REHEARSAL_IMAGE = $candidateImage
    Invoke-Docker @compose run --rm -T web python manage.py migrate --noinput
    Invoke-Docker @compose run --rm -T web python manage.py migrate --check
    Invoke-Docker @compose up -d --wait --force-recreate --no-deps web
    Test-Release 'candidate image on the upgraded schema' -KeepRefund

    $env:BOSOGO_REHEARSAL_IMAGE = $previousImage
    Invoke-Docker @compose up -d --wait --force-recreate --no-deps web
    Test-Release 'previous image after rollback, with the upgraded schema'
    $refundRollback = Test-RecordedRefundRollback
    if ($refundRollback -eq 'blocked') {
        Write-Warning 'The previous image misreports a recorded refund. Do not resume booking or cash operations on that image after refunds have been recorded.'
    }
    $after = Invoke-Docker @compose exec -T db psql -X -qAt -v ON_ERROR_STOP=1 -U bosogo -d bosogo -c $checkBooking
    if ($after -ne $before) { throw 'The baseline booking IDs changed during the rehearsal.' }

    [pscustomobject]@{
        PreviousSha = $previous
        CandidateSha = $candidate
        BackupSha256 = $backup.SHA256
        RestoredBookings = $restored.Verification.bookings
        RestoreSeconds = $restored.RestoreSeconds
        RollbackReadWrite = 'passed'
        RollbackWithRecordedRefund = $refundRollback
    }
}
finally {
    if ($stackCreated) {
        & docker @compose down --volumes --remove-orphans
        if ($LASTEXITCODE -ne 0) { Write-Warning "Could not remove rehearsal project $project." }
    }
    if ($images) {
        & docker image rm @images | Out-Null
        if ($LASTEXITCODE -ne 0) { Write-Warning "Could not remove all rehearsal image tags for $project." }
    }
    [Environment]::SetEnvironmentVariable('BOSOGO_REHEARSAL_IMAGE', $priorImageOverride, 'Process')
    if ($scratchCreated -and (Test-Path -LiteralPath $scratch -PathType Container)) {
        $resolved = (Resolve-Path -LiteralPath $scratch).Path
        if ($resolved -eq (Join-Path $tempRoot $project)) {
            Remove-Item -LiteralPath $resolved -Recurse
        }
    }
}
