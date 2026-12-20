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

test('notice opens in the current tab and links back to the dashboard', () => {
  const links = index.match(/<a\b[^>]*href="privacy\.html"[^>]*>[^<]+<\/a>/g) || [];
  assert.equal(links.length, 3);
  for (const link of links) {
    assert.doesNotMatch(link, /\btarget\s*=|เปิดในแท็บใหม่/);
    assert.match(link, />ประกาศความเป็นส่วนตัว \(ฉบับร่าง\)<\/a>/);
  }
  assert.match(html, /<a\b[^>]*href="index\.html"[^>]*>กลับไปยังระบบ<\/a>/);
});

test('notice has accessible responsive structure', () => {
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
    'ผู้ดำเนินการต้องเผยแพร่ช่องทางติดต่อจริงก่อนใช้งาน',
  ]) assert.ok(html.includes(text), `Missing: ${text}`);
});

test('draft assigns contact responsibilities without personal details', () => {
  assert.match(html, /id="privacy-contact"/);
  assert.match(html, /<h2 id="contact-title">ผู้รับผิดชอบเมื่อนำระบบไปใช้<\/h2>/);
  assert.match(html, /ผู้ดำเนินการต้องระบุผู้ควบคุมข้อมูล/);
  assert.doesNotMatch(html, /siwapad\.p@|นายศิวภาส/);
  assert.match(html, /href="#privacy-contact"/);
  assert.match(html, /ยังไม่ใช่ประกาศฉบับสมบูรณ์/);
  assert.doesNotMatch(html, /mailto:\s*\[กรอกอีเมลโครงการ\]/);
  assert.doesNotMatch(html, /มหาวิทยาลัย/);
});

test('notice distinguishes browser webcam from recording a source clip', () => {
  assert.match(html, /ใน Docker เว็บแคมส่งภาพผ่านเบราว์เซอร์ไปยังเซิร์ฟเวอร์ในเครื่อง/);
  assert.match(html, /โดยไม่ขอเสียง/);
  assert.match(html, /หากหลุดหรือรีเฟรชจะไม่เริ่มต่ออัตโนมัติ/);
  assert.match(html, /ไม่เก็บวิดีโอเว็บแคมเต็ม/);
});

test('local auth is distinguished from legacy and invalid modes', async () => {
  const storage = { archive_enabled: false, analysis_storage: 'local', automatic_deletion: false };
  const local = await statusFor({ storage, auth: { enabled: true, mode: 'local' } });
  assert.match(local, /แฮชรหัสผ่านในเครื่อง/);
  assert.match(local, /7 วัน/);
  assert.doesNotMatch(local, /เปิดใช้ Supabase Auth/);
  assert.match(await statusFor({ storage, auth: { enabled: false, mode: 'local' } }), /ไม่สามารถยืนยัน/);
  assert.match(await statusFor({ storage, auth: { enabled: true, mode: 'unknown' } }), /ไม่สามารถยืนยัน/);
});

test('footer opens distinct respondent forms beside the notice without passing analysis data', () => {
  const footer = index.match(/<footer\b[^>]*>[\s\S]*?<\/footer>/)[0];
  assert.match(footer, /href="privacy\.html"/);
  assert.match(footer, /\bflex-wrap\b/);
  const links = [...footer.matchAll(/<a\b[^>]*href="(https:\/\/docs\.google\.com\/forms\/[^\"]+)"[^>]*>([^<]+)<\/a>/g)];
  assert.deepEqual(links.map(([, , label]) => label), ['แบบประเมินก่อนใช้', 'แบบประเมินหลังใช้']);
  assert.equal(new Set(links.map(([, url]) => url)).size, 2);
  for (const [tag, url, label] of links) {
    assert.match(url, /^https:\/\/docs\.google\.com\/forms\/d\/e\/[\w-]+\/viewform$/);
    assert.match(tag, /target="_blank"/);
    const rel = tag.match(/rel="([^"]+)"/)?.[1].split(/\s+/) || [];
    assert.ok(rel.includes('noopener') && rel.includes('noreferrer'));
    assert.ok(tag.includes(`aria-label="${label} เปิดในแท็บใหม่"`));
  }
  assert.match(html, /ระบบไม่ส่งข้อมูลบัญชี รหัสรอบ รายงาน หรือคลิปไปกับลิงก์/);
  assert.match(html, /คำตอบที่ผู้ตอบส่งจะเก็บใน Google Forms แยกจากรายงานและคลิปบนเครื่อง/);
  assert.match(html, /ใช้รหัสสุ่มจากผู้จัดเพื่อจับคู่คำตอบทั้งสองแบบ ไม่ขอชื่อ อีเมล รหัสนักศึกษา หรือไฟล์แนบ/);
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
