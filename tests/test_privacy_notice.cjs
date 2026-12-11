const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'dashboard/privacy.html'), 'utf8');
const css = fs.readFileSync(path.join(root, 'dashboard/privacy.css'), 'utf8');
const index = fs.readFileSync(path.join(root, 'dashboard/index.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];

async function statusFor(config, ok = true) {
  const status = { textContent: '' };
  const context = {
    document: { getElementById: () => status },
    fetch: async () => ({ ok, json: async () => config }),
  };
  await vm.runInNewContext(script, context);
  return status.textContent;
}

test('notice is reachable and has accessible responsive structure', () => {
  const links = index.match(/<a\b[^>]*href="privacy\.html"[^>]*>/g) || [];
  assert.equal(links.length, 3);
  for (const link of links) {
    assert.match(link, /target="_blank"/);
    assert.match(link, /rel="[^"]*\bnoopener\b/);
    assert.match(link, /aria-label="[^"]*เปิดในแท็บใหม่/);
  }
  assert.match(html, /<html lang="th">/);
  assert.match(html, /<main id="main"/);
  assert.match(html, /<h1>ประกาศความเป็นส่วนตัว<\/h1>/);
  assert.match(html, /role="status" aria-live="polite"/);
  assert.match(html, /name="viewport"/);
  assert.match(css, /:focus-visible/);
  assert.match(css, /@media \(max-width: 480px\)/);
  assert.doesNotMatch(html, /<script[^>]+src=|<link[^>]+https?:/);
});

test('draft describes purpose, access, browser storage and pending rights process', () => {
  for (const text of [
    'วัตถุประสงค์และขอบเขตการใช้', 'สาธิตในการศึกษาและวิจัย', 'ลงโทษทางวินัย', 'วินิจฉัยทางการแพทย์', 'พิสูจน์ตัวตน',
    'ผู้ที่อาจเข้าถึงข้อมูล', 'ผู้ดูแลระบบปฏิบัติการ', 'ผู้รับไฟล์',
    'คุกกี้เซสชัน', 'คุกกี้เพื่อการตลาด',
    'สิทธิและการยื่นคำขอ', 'เงื่อนไขและข้อยกเว้นตามกฎหมาย',
    'ยังไม่มีช่องทางที่ใช้ยื่นคำขอได้จนกว่าจะระบุอีเมลจริง',
  ]) assert.ok(html.includes(text), `Missing: ${text}`);
});

test('draft names the project contact role and links to the contact section', () => {
  assert.match(html, /id="privacy-contact"/);
  assert.match(html, /<h2 id="contact-title">\s*ผู้ดูแลโครงการ(?:และผู้ติดต่อเรื่องข้อมูลส่วนบุคคล)?\s*<\/h2>/);
  assert.match(html, /<p>\s*ชื่อ:\s*[^<]+<\/p>/);
  assert.match(html, /<p>\s*อีเมล:\s*[^<]+<\/p>/);
  assert.match(html, /href="#privacy-contact"/);
  assert.match(html, /ยังไม่ใช่ประกาศฉบับสมบูรณ์/);
  assert.doesNotMatch(html, /mailto:\s*\[กรอกอีเมลโครงการ\]/);
  assert.doesNotMatch(html, /มหาวิทยาลัย/);
});

test('footer opens the respondent form beside the notice without passing analysis data', () => {
  const footer = index.match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)[0];
  assert.match(footer, /href="privacy\.html"/);
  const link = footer.match(/<a\b[^>]*href="(https:\/\/docs\.google\.com\/forms\/[^\"]+)"[^>]*>แบบสอบถามการใช้งาน<\/a>/);
  assert.ok(link, 'Feedback survey link is missing');
  assert.match(link[1], /^https:\/\/docs\.google\.com\/forms\/d\/e\/[\w-]+\/viewform$/);
  assert.match(link[0], /target="_blank"/);
  assert.match(link[0], /rel="[^"]*\bnoopener\b[^"]*\bnoreferrer\b/);
  assert.match(html, /คำตอบที่ผู้ตอบส่งจะเก็บใน Google Forms แยกจากรายงานและคลิปบนเครื่อง/);
});

test('valid local and cloud configuration is described explicitly', async () => {
  const local = await statusFor({ storage: { archive_enabled: false, analysis_storage: 'local', automatic_deletion: false }, auth: { enabled: true } });
  assert.match(local, /ปิดคลังคลาวด์/);
  assert.match(local, /เปิดใช้ Supabase Auth/);
  const cloud = await statusFor({ storage: { archive_enabled: true, analysis_storage: 'local_and_cloud', automatic_deletion: false }, auth: { enabled: false } });
  assert.match(cloud, /ในเครื่องและคลังคลาวด์/);
  assert.match(cloud, /ไม่ได้เปิดใช้ Supabase Auth/);
});

test('missing, contradictory, or failed configuration cannot imply local storage', async () => {
  const configs = [
    {},
    { storage: { archive_enabled: false, analysis_storage: 'local_and_cloud', automatic_deletion: false }, auth: { enabled: true } },
    { storage: { archive_enabled: false, analysis_storage: 'local', automatic_deletion: true }, auth: { enabled: true } },
    { storage: { archive_enabled: false, analysis_storage: 'local', automatic_deletion: false }, auth: { enabled: 'false' } },
  ];
  for (const config of configs) assert.match(await statusFor(config), /ไม่สามารถยืนยัน/);
  assert.match(await statusFor({}, false), /ไม่สามารถยืนยัน/);
});
