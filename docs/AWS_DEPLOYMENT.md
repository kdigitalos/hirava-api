# Deploying Hirava to AWS from GitHub

Both repositories deploy themselves with GitHub Actions (`.github/workflows/deploy.yml`):

| Push to | Runs | Deploys to | Approval |
|---|---|---|---|
| any pull request | tests / type check / build | nothing | none |
| `dev` | tests, then deploy | AWS dev | automatic |
| `qa` | tests, then deploy | AWS qa | automatic |
| `main` | tests, then deploy | AWS production | a required reviewer approves in GitHub |

A branch deploys only when listed in the repository variable `AWS_DEPLOY_BRANCHES` (e.g. `main`). Other pushes only run the
checks, so nothing fails while AWS is being prepared.

GitHub never holds AWS keys: it signs in through OIDC to a role that trusts only these two repositories.
Database migrations are **not** run by the pipeline; they remain a separate, approved step.

## Architecture (per environment)

- **ECS Fargate** cluster with two services: `api` (this repo, port 8000) and `web` (hirava-frontend, port 3000).
- **Application Load Balancer** with an ACM certificate: `web` on the app domain, `api` on the API domain.
  Health checks: web `GET /login`, api `GET /api/v1/health`.
- Existing **RDS** and **S3**, unchanged. Tasks run in the same region and VPC as RDS.
- **Secrets Manager** for every secret; the task definitions reference them. Logs go to **CloudWatch**.
- **ECR** repositories `hirava-api` and `hirava-web`.

Fargate keeps the API process running, so live voice interviews and the background workers (screening, operations,
storage cleanup, scheduled maintenance) run inside the API. The load balancer passes the visitor's real IP, which
office-network check-in uses (the web proxy forwards it with `HIRAVA_PROXY_SECRET`).

## One-time AWS setup

1. **OIDC provider** for GitHub: `token.actions.githubusercontent.com`, audience `sts.amazonaws.com`.
2. **Deploy role** (one per environment, e.g. `hirava-github-deploy-dev`) with this trust policy:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": { "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com" },
       "Action": "sts:AssumeRoleWithWebIdentity",
       "Condition": {
         "StringEquals": { "token.actions.githubusercontent.com:aud": "sts.amazonaws.com" },
         "StringLike": { "token.actions.githubusercontent.com:sub": [
           "repo:ahfi0999/hirava-backend:environment:dev",
           "repo:ahfi0999/hirava-frontend:environment:dev"
         ] }
       }
     }]
   }
   ```

   Use `environment:qa` / `environment:production` for the other roles. Permissions: push to the two ECR
   repositories, `ecs:DescribeTaskDefinition`, `ecs:RegisterTaskDefinition`, `ecs:UpdateService`,
   `ecs:DescribeServices`, and `iam:PassRole` on the task execution and task roles only.
3. **ECR** repositories, **ECS** cluster, services and an initial task definition per service, the **load balancer**,
   **certificate** and **DNS** records.
4. **Secrets Manager** entries, referenced from the task definitions:
   - API: `DATABASE_URL`, `JWT_SECRET`, `AUTH0_*`, `OPENAI_API_KEY` / `GROQ_API_KEY`, `AWS_BUCKET_NAME`,
     `SENDGRID_API_KEY` or SMTP settings, `TALENT_SOURCE_KEY` (encrypts saved connector and integration secrets; keep it the same as today or saved keys cannot be read), `PROXY_SECRET`.
     The API's task role grants S3 access, so no AWS access keys are needed in the container.
   - Web: `HIRAVA_API_URL` (the API's address), `APP_BASE_URL`, `AUTH0_DOMAIN`, `AUTH0_CLIENT_ID`,
     `AUTH0_CLIENT_SECRET`, `AUTH0_SECRET`, `AUTH0_AUDIENCE`, `HIRAVA_PROXY_SECRET` (same value as the API's
     `PROXY_SECRET`).
5. **Auth0**: add the new web address to the application's allowed callback, logout and web origin URLs.

## One-time GitHub setup (both repositories)

1. Settings → Environments: create `dev`, `qa`, `production`. Add **required reviewers** to `production`.
2. In each environment add the variables: `AWS_REGION`, `AWS_ROLE_ARN`, `ECR_REPOSITORY`, `ECS_CLUSTER`,
   `ECS_SERVICE`, `ECS_TASK_FAMILY`, `CONTAINER_NAME` (frontend also `NEXT_PUBLIC_AUTH0_NAMESPACE` if used).
3. Settings → Variables → Repository: `AWS_DEPLOY_BRANCHES` = the branches to deploy, e.g. `main` or `dev,qa,main`.

## Rolling back

Every image is tagged with its commit. In ECS, update the service to the previous task definition revision, or
re-run the earlier successful workflow in GitHub Actions.

## Demo day

Raise the ECS service's desired count (e.g. 1 → 3) and the RDS size the day before, warm the pages on the morning,
and scale back afterwards. Freeze `main` two or three days before.
