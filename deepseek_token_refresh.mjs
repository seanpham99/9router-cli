#!/usr/bin/env node
// DeepSeek Web token refresher for 9Router.
//
// The deepseek-web provider authenticates with the `userToken` from
// chat.deepseek.com localStorage: a short-lived (~24h) session token that
// the web app itself renews while a browser session stays logged in.
// This script opens 9Router's shared browser profile
// (~/.9router/browser-profiles/default), reads the current userToken, and
// writes it into the deepseek-web connection in 9Router's DB.
//
// Modes:
//   node deepseek_token_refresh.mjs           refresh once (cron, every 6h)
//   node deepseek_token_refresh.mjs --login   headed login; polls up to 10
//                                             min for a human login, then
//                                             captures + stores the token
// The token itself is never printed; it travels to the DB updater over
// stdin.

import { createRequire } from "node:module";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const require = createRequire(import.meta.url);
const HOME = os.homedir();
const PROFILE_DIR = path.join(HOME, ".9router", "browser-profiles", "default");
const ORIGIN = "https://chat.deepseek.com";
const LOGIN_MODE = process.argv.includes("--login");

function loadChromium() {
  const candidates = [
    process.env.PLAYWRIGHT_CORE_PATH,
    path.join(HOME, ".9router/runtime/node_modules/playwright-core"),
  ].filter(Boolean);
  for (const candidate of candidates) {
    try {
      return require(candidate).chromium;
    } catch {
      // try next candidate
    }
  }
  throw new Error("playwright-core not found (looked in ~/.9router/runtime)");
}

function findChromeBinary() {
  const fromEnv = process.env.NINEROUTER_BROWSER_BIN || process.env.CHROME_PATH;
  if (fromEnv && fs.existsSync(fromEnv)) return fromEnv;
  const cache = path.join(HOME, ".cache/ms-playwright");
  const versions = fs
    .readdirSync(cache)
    .filter((name) => /^chromium-\d+$/.test(name))
    .sort()
    .reverse();
  for (const version of versions) {
    const binary = path.join(cache, version, "chrome-linux64/chrome");
    if (fs.existsSync(binary)) return binary;
  }
  throw new Error("No Chromium binary found (set NINEROUTER_BROWSER_BIN)");
}

function clearSingletonLocks(profileDir) {
  for (const name of ["SingletonLock", "SingletonSocket", "SingletonCookie"]) {
    try {
      fs.rmSync(path.join(profileDir, name), { force: true });
    } catch {
      // best effort
    }
  }
}

async function launch(chromium, headless) {
  fs.mkdirSync(PROFILE_DIR, { recursive: true });
  const executablePath = findChromeBinary();
  const options = {
    headless,
    executablePath,
    viewport: headless ? { width: 1280, height: 800 } : null,
    args: [
      "--disable-blink-features=AutomationControlled",
      "--no-sandbox",
      "--disable-dev-shm-usage",
    ],
  };
  try {
    return await chromium.launchPersistentContext(PROFILE_DIR, options);
  } catch (err) {
    if (!/ProcessSingleton|SingletonLock/i.test(String(err?.message || ""))) throw err;
    clearSingletonLocks(PROFILE_DIR);
    return await chromium.launchPersistentContext(PROFILE_DIR, options);
  }
}

async function readUserToken(page) {
  try {
    // Anonymous visitors land on /sign_in and the site may store a short
    // guest value under userToken — never accept that as a session token.
    if (page.url().includes("/sign_in")) return null;
    const raw = await page.evaluate(() => localStorage.getItem("userToken"));
    if (!raw) return null;
    let token = String(raw).trim();
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.value === "string" && parsed.value) {
        token = parsed.value;
      }
    } catch {
      // raw token string, not JSON
    }
    // Real session tokens observed at 92 chars; guest values are ~30.
    return token.length >= 60 ? token : null;
  } catch {
    return null;
  }
}

function storeToken(token) {
  const updater = `
import json, sqlite3, sys, os
token = sys.stdin.read().strip()
db = os.path.expanduser("~/.9router/db/data.sqlite")
conn = sqlite3.connect(db)
row = conn.execute(
    "SELECT id, data FROM providerConnections WHERE provider='deepseek-web' AND isActive=1 ORDER BY createdAt DESC LIMIT 1"
).fetchone()
if not row:
    print("db: no active deepseek-web connection")
    sys.exit(0)
conn_id, data_raw = row
data = json.loads(data_raw) if data_raw else {}
if data.get("apiKey") == token:
    print("db: token unchanged (len=" + str(len(token)) + ")")
else:
    data["apiKey"] = token
    data["testStatus"] = "active"
    data["lastError"] = None
    conn.execute("UPDATE providerConnections SET data=? WHERE id=?", (json.dumps(data), conn_id))
    conn.commit()
    print("db: token updated (len=" + str(len(token)) + ")")
conn.close()
`;
  const out = execFileSync("python3", ["-c", updater], {
    input: token,
    encoding: "utf-8",
    timeout: 30000,
  });
  process.stdout.write(out);
}

async function main() {
  const chromium = loadChromium();
  const headless = LOGIN_MODE ? false : !process.env.DISPLAY;
  const context = await launch(chromium, headless);
  try {
    const page = context.pages()[0] || (await context.newPage());
    if (!LOGIN_MODE) {
      await page.goto(ORIGIN + "/", { timeout: 45000, waitUntil: "domcontentloaded" }).catch(() => {});
      await page.waitForTimeout(4000);
      const token = await readUserToken(page);
      if (!token) {
        console.log("WARN: no userToken in profile (session dead or never logged in)");
        return;
      }
      storeToken(token);
      return;
    }
    // Login mode: open the sign-in page and poll for the human login.
    await page.goto(ORIGIN + "/sign_in", { timeout: 45000, waitUntil: "domcontentloaded" }).catch(() => {});
    console.log("login: waiting for sign-in in the browser window (up to 10 min)...");
    const windowMs =
      parseInt(process.env.DEEPSEEK_LOGIN_TIMEOUT_MS || "", 10) || 10 * 60 * 1000;
    const deadline = Date.now() + windowMs;
    while (Date.now() < deadline) {
      const token = await readUserToken(page).catch(() => null);
      if (token) {
        console.log("login: userToken captured (len=" + token.length + ")");
        storeToken(token);
        return;
      }
      await page.waitForTimeout(3000);
    }
    console.log("WARN: login timed out after 10 min (no userToken captured)");
  } finally {
    await context.close().catch(() => {});
  }
}

main().catch((err) => {
  console.error("FAIL:", err?.message || String(err));
  process.exit(1);
});
