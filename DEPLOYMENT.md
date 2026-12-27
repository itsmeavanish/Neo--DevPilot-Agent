# Deployment Guide

The production backend is a Render web service:
`https://neo-api-oths.onrender.com`. The Phone app and the Laptop Agent are
deployed separately from it and both default to that address (see
`SETUP_GUIDE.txt`).

## Local development

```bash
pip install -e .
python run.py
```

The server listens on `http://localhost:8000` (`python run.py --dev` for
auto-reload). That is fine for working against the API from this machine. A
real phone cannot reach `localhost`: to test with a phone, deploy the backend
as below, or serve it on your LAN and use that address both as the Server URL
in the app and as the `install.bat` argument for the agent.

## Render (production)

1. Push to GitHub
2. Go to [render.com](https://render.com)
3. New → Web Service → Connect repo
4. Settings:
   - Environment: Docker
   - Dockerfile: `Dockerfile.cloud`

   (`render.yaml` at the repo root holds the same settings.)
5. Add env vars:
   ```
   JARVIS_API_KEY=your-key
   OPENAI_API_KEY=sk-...
   ```

Deploys are triggered manually. See "Deploying to Render via GitHub Actions"
below.

## Fly.io

```bash
fly auth login
fly launch
fly deploy
```

## GitHub Actions Deployment

Deploys to production are dispatched by hand. Merging to `main` never
deploys anything on its own.

### Deploying to Render via GitHub Actions

1. In your Render Dashboard, go to your Web Service settings and find the **Deploy Hook** URL.
2. Go to your GitHub repository → **Settings** → **Secrets and variables** → **Actions**.
3. Create a new repository secret:
   - Name: `RENDER_DEPLOY_HOOK_URL`
   - Secret: (Paste the Deploy Hook URL from Render)
4. Run the workflow in `.github/workflows/deploy-render.yml` from the Actions tab
   (or `gh workflow run deploy-render.yml -f confirm=deploy`) on a revision that has
   passed the test suite. It runs the tests first and only triggers the deploy when
   they pass.

Fly.io deploys are run by hand with the `fly` commands above.

## Custom Domain via GitHub Student Developer Pack

If you have the [GitHub Student Developer Pack](https://education.github.com/pack), you can get a free custom domain (e.g., from Namecheap, Name.com, or .tech domains). Note that **GitHub Pages cannot host a Python backend**, so you must host the backend on Render, Fly.io, or DigitalOcean, and then point your custom domain to that service.

### 1. Claim Your Free Domain
1. Go to the [GitHub Student Developer Pack](https://education.github.com/pack) and authenticate.
2. Find the offer for **Namecheap** (.me), **Name.com**, or **.tech domains**.
3. Follow their instructions to register your free domain name.

### 2. Connect Custom Domain to Render
1. In your Render Dashboard, select your Web Service.
2. Go to **Settings** → scroll down to **Custom Domains**.
3. Click **Add Custom Domain** and enter your new domain (e.g., `api.yourdomain.com`).
4. Render will provide a DNS record to add (usually a `CNAME` pointing to `your-app.onrender.com`).
5. Go to your domain registrar's DNS settings (Namecheap/Name.com/.tech) and add the `CNAME` record provided by Render.

### 3. Connect Custom Domain to Fly.io
1. In your terminal, add the certificate for your custom domain:
   ```bash
   fly certs add api.yourdomain.com
   ```
2. Run `fly ips list` to get the IPv4 and IPv6 addresses for your app.
3. Go to your domain registrar's DNS settings and add:
   - An `A` record pointing to the IPv4 address.
   - An `AAAA` record pointing to the IPv6 address.
4. Run `fly certs show api.yourdomain.com` to check the status of your SSL certificate.

## Build APK

```bash
cd Frontend
npm install -g eas-cli
eas login
eas build --platform android --profile preview --local
```

## Environment Variables

| Variable | Description |
|----------|-------------|
| `JARVIS_API_KEY` | API authentication key |
| `JARVIS_LLM_PROVIDER` | `ollama`, `openai`, `copilot`, or `gemini` |
| `OPENAI_API_KEY` | OpenAI API key (if using) |
| `JARVIS_GEMINI_API_KEY` | Google Gemini API key (if using) |
