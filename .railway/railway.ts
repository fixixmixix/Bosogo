import { defineRailway, github, postgres, project, service } from "railway/iac";

export default defineRailway((ctx) => {
  const db = postgres("Postgres");
  const source = github("hatakasichess/BosoGo", { branch: "main" });
  const shared = {
    DATABASE_URL: db.env.DATABASE_URL,
    DJANGO_SECRET_KEY: ctx.shared.DJANGO_SECRET_KEY,
  };

  const web = service("web", {
    source,
    healthcheck: "/healthz",
    preDeploy: "python manage.py migrate --noinput && python manage.py seed_demo",
    env: {
      ...shared,
      BOSOGO_BEHIND_HTTPS_PROXY: "1",
      BOSOGO_DEMO_OWNER_PASSWORD: ctx.shared.BOSOGO_DEMO_OWNER_PASSWORD,
      TELEGRAM_BOT_USERNAME: ctx.shared.TELEGRAM_BOT_USERNAME,
    },
  });

  const bot = service("bot", {
    source,
    start: "python manage.py runbot",
    replicas: 1,
    env: {
      ...shared,
      TELEGRAM_BOT_TOKEN: ctx.shared.TELEGRAM_BOT_TOKEN,
      TELEGRAM_BOT_USERNAME: ctx.shared.TELEGRAM_BOT_USERNAME,
    },
  });

  return project(ctx.projectName || "BosoGo", { resources: [db, web, bot] });
});
