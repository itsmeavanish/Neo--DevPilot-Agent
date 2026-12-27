import './env.js';
import { createApp } from './app.js';
import { initDb } from './db/index.js';
import { reportAdminKeyAtStartup } from './middleware/adminAuth.js';
import { startHealthChecker } from './services/health.js';
import { startModelVerifier } from './services/verify.js';
import { seedKeysFromEnv } from './services/seedKeys.js';

const PORT = process.env.PORT ?? 3001;

async function main() {
  initDb();
  seedKeysFromEnv();
  reportAdminKeyAtStartup(); // a locked dashboard should say so at boot, not on the first refused request
  const app = createApp();

  app.listen(Number(PORT), '0.0.0.0', () => {
    console.log(`Server running on http://0.0.0.0:${PORT}`);
    console.log(`Proxy endpoint: http://0.0.0.0:${PORT}/v1/chat/completions`);
    startHealthChecker();
    startModelVerifier();
  });
}

main().catch(console.error);
