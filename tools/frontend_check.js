// 前端运行时检查：在 Node 的 vm 沙箱里跑 web/index.html 里的前端脚本，
// 注入真实接口数据后断言关键交互都渲染出来了。
//
// 环境里没有 Playwright，无头 Chromium 又不含 MP3 解码，
// 所以前端只能这样验证：真数据 + 假 DOM，断言生成的 HTML 字符串。
//
// 用法：node tools/frontend_check.js <数据json>
// 数据json 由 selftest.py 生成，形如
//   {"state": {...api/state...}, "cast": {...api/cast...}, "trash": {...api/trash...}}
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..');
const dataFile = process.argv[2];
if (!dataFile) {
  console.error('用法：node tools/frontend_check.js <数据json>');
  process.exit(2);
}
const data = JSON.parse(fs.readFileSync(dataFile, 'utf8'));

const html = fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8');
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) {
  console.error('FAIL 没找到 <script> 块');
  process.exit(1);
}

// ---- 假 DOM：够用就行，只记录 innerHTML，不做布局
function makeEl(id) {
  return {
    id: id, innerHTML: '', textContent: '', value: '', scrollTop: 0,
    dataset: {}, style: {}, children: [],
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    addEventListener() {}, removeEventListener() {},
    appendChild(c) { this.children.push(c); return c; },
    remove() {}, focus() {}, click() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
    getAttribute() { return null; }, setAttribute() {},
  };
}
const els = {};
const sandbox = {
  console,
  document: {
    getElementById(id) {
      if (!els[id]) els[id] = makeEl(id);
      return els[id];
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    createElement(tag) { return makeEl(tag); },
    addEventListener() {}, removeEventListener() {},
    body: makeEl('body'),
  },
  localStorage: {getItem() { return null; }, setItem() {}, removeItem() {}},
  location: {hash: '', href: 'http://127.0.0.1:8788/'},
  navigator: {userAgent: 'node'},
  setTimeout() { return 0; }, clearTimeout() {}, setInterval() { return 0; }, clearInterval() {},
  fetch: async (url) => {
    const u = String(url);
    if (u.indexOf('/api/state') === 0) return {ok: true, json: async () => data.state || {}};
    if (u.indexOf('/api/cast?') === 0) return {ok: true, json: async () => data.cast || {}};
    if (u.indexOf('/api/trash') === 0) return {ok: true, json: async () => data.trash || {entries: []}};
    if (u.indexOf('/api/settings') === 0) {
      return {ok: true, json: async () => ({
        llm: {has_key: false, key_source: '', key_storage: '', key_hint: '',
              base_url: '', model: '', cfg_path: '', env_override: false, batching_note: ''},
        system: {root: 'C:/', gpu: null, disk_free_gb: 1, disk_total_gb: 2},
        post: {target_i: -16, target_tp: -1.5, target_lra: 11},
        layout: [
          {path: 'outputs/final/<书名>', kind: '产物', desc: '成品 mp3/srt/lrc —— 成品库读它',
           base: 'outputs/final', files: 3, size: 1024, exists: true},
          {path: 'data/books/<书名>', kind: '输入', desc: '正文、分章、人物统计、选角计划',
           base: 'data/books', files: 2, size: 512, exists: true},
        ],
      })};
    }
    if (u.indexOf('/api/models') === 0) return {ok: true, json: async () => ({models: null})};
    return {ok: true, json: async () => ({})};
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
sandbox.window.confirm = () => true;
sandbox.window.alert = () => {};
sandbox.window.addEventListener = () => {};
// 播放器会 new Audio()，沙箱里没有，补一个只会静默的空壳
sandbox.Audio = function () {
  return {play() {}, pause() {}, load() {}, currentTime: 0, duration: 0,
          addEventListener() {}, removeEventListener() {}, setAttribute() {}};
};

vm.createContext(sandbox);
try {
  new vm.Script(m[1], {filename: 'index.html<script>'});
} catch (e) {
  console.error('FAIL 前端 JS 语法错误：' + e.message);
  process.exit(1);
}

const checks = [];
function check(name, ok, detail) {
  checks.push({name: name, ok: !!ok, detail: detail || ''});
}

(async () => {
  try {
    vm.runInContext(m[1], sandbox, {filename: 'index.html<script>'});
  } catch (e) {
    console.error('FAIL 前端脚本执行异常：' + (e && e.message));
    process.exit(1);
  }
  // boot() 是异步的，等它把真实数据灌进来
  await new Promise(r => setTimeout(r, 0));
  await new Promise(r => setTimeout(r, 0));

  const S = sandbox;
  const books = S.viewBooks ? S.viewBooks() : '';
  check('书目页有删除本书入口', books.indexOf('data-act="del-book"') > -1);
  check('书目页有打开文件夹', books.indexOf('data-act="open-folder"') > -1);

  const jobs = S.viewJobs ? S.viewJobs() : '';
  check('任务页有删除记录入口', jobs.indexOf('data-act="del-job"') > -1,
        'JOBS=' + (S.JOBS ? S.JOBS.length : '?') + ' 片段=' +
        jobs.slice(jobs.indexOf('job-list'), jobs.indexOf('job-list') + 220));

  const voices = S.viewVoices ? S.viewVoices() : '';
  check('音色库有删除入口', voices.indexOf('data-act="del-voice"') > -1);
  check('音色库有按书筛选', voices.indexOf('data-act="voice-book"') > -1);

  // 按书筛选要有实际效果：切到角色最少的一本书，音色列表应变短
  const pick = vm.runInContext(
    '(function(){var b=BOOKS.slice().sort(function(x,y){' +
    'return (x.roleCount||0)-(y.roleCount||0);})[0];' +
    'return b ? [b.id, VOICES.length, voicesFiltered().length] : null;})()', sandbox);
  if (pick) {
    vm.runInContext('state.voiceBook = ' + JSON.stringify(pick[0]), sandbox);
    const after = vm.runInContext('voicesFiltered().length', sandbox);
    check('按书筛选后音色变少', after < pick[1],
          '《' + pick[0] + '》' + after + '/' + pick[1] + ' 个');
  } else {
    // 没有书可切时这条无从验证，不算失败
    console.log('  SKIP 按书筛选后音色变少（没有书）');
  }

  const outs = S.viewOutputs ? S.viewOutputs() : '';
  check('成品库有单章删除入口', outs.indexOf('data-act="del-output"') > -1);

  // 整本删除只在选中某个作品时出现，先切到一个作品再看
  const firstWork = S.outputWorks ? (S.outputWorks()[0] || '') : '';
  if (firstWork) {
    vm.runInContext('state.outBook = ' + JSON.stringify(firstWork), sandbox);
  }
  const outsOne = S.viewOutputs ? S.viewOutputs() : '';
  check('成品库有整本删除入口', outsOne.indexOf('data-act="del-output-book"') > -1,
        firstWork || '没有作品');

  // 选角页的角色详情只在选中某个角色时渲染，先选中第一个
  const firstChar = vm.runInContext('CAST && CAST.characters && CAST.characters.length ? CAST.characters[0].name : ""', sandbox);
  if (firstChar) {
    vm.runInContext('CAST_SEL = ' + JSON.stringify(firstChar), sandbox);
  }
  const cast = S.viewCast ? S.viewCast() : '';
  check('选角页有清除音色入口', cast.indexOf('data-act="del-cast"') > -1);
  check('音色库有克隆音色入口', voices.indexOf('data-act="open-clone"') > -1);
  check('选角页有从已有音色选用', cast.indexOf('data-act="cast-assign"') > -1);

  // 回收站有内容时才显示「清空回收站」按钮，先塞一条再渲染
  vm.runInContext('TRASH = [{id:"t1",label:"测试条目",created:"2026-12-07 10:00:00",' +
                  'kind:"book",items:[{rel:"data/books/x",op:"move"}]}]', sandbox);
  const settings = S.viewSettings ? S.viewSettings() : '';
  check('设置页有回收站区块', settings.indexOf('回收站') > -1);
  check('设置页有目录结构区块', settings.indexOf('目录结构') > -1);
  check('设置页有清除所有数据入口', settings.indexOf('data-act="open-reset"') > -1);
  check('设置页有清空回收站入口', settings.indexOf('data-act="trash-empty"') > -1);

  // 回收站要有独立入口，不能只藏在设置页里
  const page = fs.readFileSync(path.join(ROOT, 'web', 'index.html'), 'utf8');
  check('侧栏有回收站入口', page.indexOf('data-view="trash"') > -1);
  const trashView = S.viewTrash ? S.viewTrash() : '';
  check('回收站视图能渲染', trashView.indexOf('回收站') > -1);

  const del = S.delIntent ? S.delIntent('book', '测试书') : null;
  check('删除意图带明细节清单', !!(del && del.items && del.items.length));
  check('删书带成品选项', !!(del && del.option && del.option.key === 'with_final'));

  // 任务实时性：步骤条必须由真实日志推断，运行日志不能是硬编码示例。
  const stepProbe = vm.runInContext(
    '(function(){' +
    'var fake={id:"probe",status:"running",alive:true,done:1,targets:10,mode:"full"};' +
    'LOG_CACHE["probe"]=["[标注] 第1章","[合成] 第1章 12/60 段"];' +
    'var a=stepsHtml(fake);' +
    'LOG_CACHE["probe"]=["[标注] 第1章","[合成] 第1章","[后期] 响度标准化…","出片 → a.mp3"];' +
    'var b=stepsHtml(fake);' +
    'return {a:a,b:b};})()', sandbox);
  check('步骤条随日志推进', stepProbe.a !== stepProbe.b &&
        stepProbe.a.indexOf('step now') > -1 && stepProbe.b.indexOf('step done') > -1,
        '标注/合成 → 出片');
  const termProbe = vm.runInContext(
    'LOG_CACHE["probe"]=["[标注] 第2章"]; termInner("probe")', sandbox);
  check('运行日志读真实缓存', termProbe.indexOf('第2章') > -1 &&
        termProbe.indexOf('10:07:09') === -1,
        '不再显示硬编码示例日志');
  check('任务页有实时轮询', page.indexOf('startJobPolling') > -1 &&
        page.indexOf("fetch('/api/state'") > -1 && page.indexOf("fetch('/api/log?job='") > -1);

  // 清空数据后前端必须真的清空：曾经的 bug 是空数组时不更新，界面保留旧数据
  vm.runInContext("applyState({voices: [], books: [], jobs: []})", sandbox);
  const nv = vm.runInContext("VOICES.length", sandbox);
  const nb = vm.runInContext("BOOKS.length", sandbox);
  check("空数据能清空界面", nv === 0 && nb === 0,
        "voices=" + nv + " books=" + nb);

  // 终止 vs 崩溃：状态文案必须区分，不能都显示"已结束"，否则用户分不清是自己
  // 停掉的还是进程崩了。后端修复后 status 为 stopped/crashed，前端据此给准话。
  const stoppedText = vm.runInContext('jobStateText({alive:false,status:"stopped"})', sandbox);
  check('终止的任务显示已终止', stoppedText === '已终止', stoppedText);
  const crashedText = vm.runInContext('jobStateText({alive:false,status:"crashed"})', sandbox);
  check('崩溃的任务显示异常退出', crashedText === '异常退出', crashedText);

  const fail = checks.filter(c => !c.ok);
  checks.forEach(c => {
    console.log('  ' + (c.ok ? 'PASS' : 'FAIL') + ' ' + c.name + (c.detail ? '  ' + c.detail : ''));
  });
  console.log('前端检查：' + checks.length + ' 项，通过 ' + (checks.length - fail.length) +
              '，失败 ' + fail.length);
  process.exit(fail.length ? 1 : 0);
})();
