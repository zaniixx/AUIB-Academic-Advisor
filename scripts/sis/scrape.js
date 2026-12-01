#!/usr/bin/env node
// Scrape AUIB's SIS course catalog and class schedules under your own student sign-in.
//
//   node scripts/sis/scrape.js [--terms 2701,2702] [--out sis_data/scrape-YYYY-MM-DD] [--max-id 1500]
//
// It opens a Chromium window on SIS. Sign in there with your AUIB account (the script never sees
// your password); the script waits until SIS has loaded, then saves, as raw HTML:
//
//   <out>/detail/<CRSE_ID>_<OFFER>.html          every course in the SIS catalog (title, credits,
//                                                description), found by scanning course IDs
//   <out>/classes/<CRSE_ID>_<OFFER>_<STRM>.html  the classes of each undergraduate course in a term
//                                                (days, times, room, instructor, seats)
//
// Then run scripts/sis/parse_scrape.py on <out>. A rerun into the same folder skips pages it has
// already saved, so it picks up where it stopped (for example after the SIS session ended).
//
// Terms are SIS term codes (STRM): the year the academic year ends in, then 1 Fall, 2 Spring,
// 3 Summer, so 2701 is 2026/2027 Fall and 2702 is 2026/2027 Spring. A term SIS does not have yet
// just returns no classes.
//
// Why not Class Search: it uses SIS's search index, which returned "An error has occurred while
// performing search" for every term in December 2026, and the classic schedule page is closed to
// students. The course pages behind "Enroll by My Requirements" are not, and accept a course ID and
// a term in the address.
//
// The output holds no personal data, but the browser profile it uses (sis_data/.browser-profile)
// holds your SIS session: sis_data/ is git-ignored and must stay out of git.

const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..', '..');
const { chromium } = require(path.join(ROOT, 'web', 'node_modules', 'playwright-core'));

const SIS = 'https://sis.auib.edu.iq';
const BASE = `${SIS}/psc/ps/EMPLOYEE/SA/c/SSR_STUDENT_FL.`;
const START = `${BASE}SSR_CLSRCH_MAIN_FL.GBL`;
const DELAY_MS = 120; // between requests, to stay gentle with SIS

function options(argv) {
  const today = new Date().toISOString().slice(0, 10);
  const opts = { terms: ['2701', '2702'], out: path.join(ROOT, 'sis_data', `scrape-${today}`), maxId: 1500 };
  for (let i = 0; i < argv.length; i++) {
    const [flag, value] = [argv[i], argv[i + 1]];
    if (flag === '--terms') { opts.terms = value.split(',').map(s => s.trim()).filter(Boolean); i++; }
    else if (flag === '--out') { opts.out = path.resolve(value); i++; }
    else if (flag === '--max-id') { opts.maxId = Number(value); i++; }
    else if (flag === '-h' || flag === '--help') { console.log(fs.readFileSync(__filename, 'utf8').split('\n').slice(1, 30).join('\n')); process.exit(0); }
    else throw new Error(`Unknown option ${flag}`);
  }
  return opts;
}

const sleep = ms => new Promise(r => setTimeout(r, ms));
const pad = n => String(n).padStart(6, '0');

async function waitForSignIn(page) {
  console.log('Sign in to SIS in the Chromium window. Waiting up to 10 minutes...');
  const deadline = Date.now() + 10 * 60 * 1000;
  while (Date.now() < deadline) {
    const url = page.url();
    if (url.startsWith(`${SIS}/psc/`) && !/login|signin|datawiza/i.test(url)) {
      const ok = await page.locator('#PT_CONTENT, .ps_content, form.PSForm').count().catch(() => 0);
      if (ok) return;
    }
    await sleep(2000);
  }
  throw new Error('Timed out waiting for the SIS sign-in');
}

async function main() {
  const opts = options(process.argv.slice(2));
  const dDir = path.join(opts.out, 'detail');
  const cDir = path.join(opts.out, 'classes');
  fs.mkdirSync(dDir, { recursive: true });
  fs.mkdirSync(cDir, { recursive: true });
  const idxFile = path.join(opts.out, 'index.json');
  const idx = fs.existsSync(idxFile) ? JSON.parse(fs.readFileSync(idxFile, 'utf8')) : { missing: {}, found: {} };
  const saveIndex = () => fs.writeFileSync(idxFile, JSON.stringify(idx, null, 1));

  const context = await chromium.launchPersistentContext(path.join(ROOT, 'sis_data', '.browser-profile'), {
    headless: false,
    viewport: { width: 1280, height: 900 },
  });
  const page = context.pages()[0] || (await context.newPage());
  await page.goto(START, { waitUntil: 'domcontentloaded' });
  await waitForSignIn(page);
  console.log('Signed in. Saving pages to', opts.out);

  let requests = 0;
  async function get(url) {
    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        // Fetched from inside the SIS page: the browser has the session and trusts SIS's
        // certificate chain, which Node does not (the server omits an intermediate certificate).
        const [status, body] = await page.evaluate(async u => {
          const r = await fetch(u, { credentials: 'include' });
          return [r.status, await r.text()];
        }, url);
        if (status !== 200) throw new Error(`HTTP ${status}`);
        requests++;
        if (requests % 100 === 0) { saveIndex(); console.log(new Date().toISOString(), `${requests} pages`); }
        await sleep(DELAY_MS);
        return body;
      } catch (e) {
        if (/Failed to fetch|NetworkError/.test(e.message)) {
          // A cross-origin redirect to the Microsoft sign-in: the SIS session has ended.
          saveIndex();
          throw new Error('The SIS session ended. Run the script again and sign in; it resumes where it stopped.');
        }
        if (attempt === 3) throw e;
        console.error(`retrying (${e.message}): ${url}`);
        await sleep(2000 * attempt);
      }
    }
  }

  async function detail(id, nbr) {
    const key = `${id}_${nbr}`;
    if (idx.found[key]) return true;
    if (idx.missing[key]) return false;
    const html = await get(`${BASE}SSR_REQ_CRSE_FL.GBL?Page=SSR_CRSE_DTL_FL&Action=U&CRSE_ID=${id}&CRSE_OFFER_NBR=${nbr}`);
    if (!html.includes('Course Career')) { idx.missing[key] = 1; return false; }
    fs.writeFileSync(path.join(dDir, `${key}.html`), html);
    idx.found[key] = { ugrd: /Course Career[\s\S]{0,400}?Undergraduate/.test(html) };
    return true;
  }

  // 1. Every course ID, first offering. 2. Further offerings (cross-listed codes) of each one found.
  for (let i = 1; i <= opts.maxId; i++) await detail(pad(i), 1);
  for (const key of Object.keys(idx.found).filter(k => k.endsWith('_1'))) {
    const id = key.split('_')[0];
    for (let nbr = 2; nbr <= 4; nbr++) if (!(await detail(id, nbr))) break;
  }
  saveIndex();
  const found = Object.entries(idx.found);
  console.log(`Catalog: ${found.length} course offerings (${found.filter(([, v]) => v.ugrd).length} undergraduate)`);

  // 3. The classes of every undergraduate course in each term.
  for (const [key, info] of found) {
    if (!info.ugrd) continue;
    const [id, nbr] = key.split('_');
    for (const strm of opts.terms) {
      const file = path.join(cDir, `${key}_${strm}.html`);
      if (fs.existsSync(file)) continue;
      const html = await get(`${BASE}SSR_CRSE_INFO_FL.GBL?Page=SSR_CRSE_INFO_FL&Action=U&ACAD_CAREER=UGRD&CRSE_ID=${id}&CRSE_OFFER_NBR=${nbr}&INSTITUTION=AUIB&STRM=${strm}`);
      fs.writeFileSync(file, html);
    }
  }
  idx.terms = opts.terms;
  idx.finished = new Date().toISOString();
  saveIndex();
  console.log(`Done: ${requests} pages fetched. Next: python scripts/sis/parse_scrape.py "${opts.out}"`);
  await context.close();
}

main().catch(e => { console.error(e.message); process.exit(1); });
