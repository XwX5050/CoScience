const papers = [
  { id: 'P1', short: '即时 AI 反馈与写作修订质量', title: '即时生成式 AI 反馈对大学生议论文修订质量的影响', meta: '虚构示例研究团队 A · 2024 · 18 页 · 准实验研究', status: '已精读', summaries: [['研究比较即时 AI 反馈与教师延迟反馈对大学生议论文修订质量的影响。','PDF p.1'],['研究采用八周准实验设计，并使用统一的写作任务和评分量规。','PDF p.3'],['样本包括两个自然班的 96 名学生，分别接受即时反馈和延迟反馈。','PDF p.5'],['即时反馈组的内容修订数量显著增加，但语言层面的提升更为明显。','PDF p.8'],['作者认为即时反馈具有辅助价值，但结论受课程周期和任务类型限制。','PDF p.10']], contribution: '区分反馈时效与修订质量，为即时反馈的教学应用提供准实验依据。', method: '两个自然班，八周准实验；双评分者编码修订类型与质量。', boundary: '仅覆盖单一课程和议论文任务，未检验长期保持效果。' },
  { id: 'P2', short: '分层 AI 反馈与修订深度', title: '分层 AI 反馈对大学生写作修订深度的影响', meta: '虚构示例研究团队 B · 2025 · 22 页 · 三组对照研究', status: '已精读', summaries: [['研究探讨提示式反馈和直接反馈如何改变大学生的写作修订深度。','PDF p.1'],['研究将反馈分为问题提示、修改定位、完整替换句三个层级，并比较修订行为。','PDF p.3'],['128 名学生来自同一写作课程，被分为提示式反馈、直接反馈和无 AI 反馈三组。','Table 1 · p.6'],['提示式反馈组产生更多内容级修订，直接反馈组的最终文本更流畅，但独立修订表现较弱。','PDF p.8'],['作者建议优先使用分层提示，同时指出单一课程样本和短期任务的适用边界。','PDF p.10']], contribution: '将反馈层级与修订深度关联，并区分最终文本质量和独立修订能力。', method: '128 名学生，三组对照；后续增加无协助写作任务。', boundary: '同一学期、同一课程样本，不能直接推广到所有学科和语言背景。' },
  { id: 'P3', short: '直接答案与渐进提示的比较', title: '直接答案还是渐进提示：AI 写作反馈的学习效应比较', meta: '虚构示例研究团队 C · 2024 · 16 页 · 随机对照研究', status: '已精读', summaries: [['研究比较直接答案与渐进提示对写作学习和反馈依赖的不同影响。','PDF p.1'],['实验通过四种提示层级逐步提供定位、解释和修改建议，而非一次给出答案。','PDF p.3'],['研究对象为 74 名一年级大学生，实验持续四周并设置后续独立写作任务。','PDF p.5'],['渐进提示组在独立写作中的表现优于直接答案组，后者出现更多原句直接采纳。','PDF p.7'],['作者认为反馈设计应保留学习者决策空间，但短期行为指标仍需长期研究验证。','PDF p.9']], contribution: '提供反馈依赖的直接比较证据，支持渐进提示而非直接生成答案。', method: '四周随机对照，四级提示阶梯与后续独立写作任务。', boundary: '样本规模较小，反馈依赖尚不能等同于长期学习能力下降。' },
  { id: 'P4', short: '学习者能动性与反馈采纳', title: '学习者能动性如何塑造 AI 反馈采纳：一项质性研究', meta: '虚构示例研究团队 D · 2023 · 20 页 · 访谈与文本分析', status: '已精读', summaries: [['研究解释相同 AI 反馈为何会在不同学生之间产生不同的修订行为。','PDF p.1'],['研究以自我效能和反馈评价为分析框架，结合访谈与修订文本进行质性编码。','PDF p.4'],['研究跟踪 18 名学生的六次写作任务，收集访谈、屏幕记录和修订历史。','PDF p.5'],['学生会根据目标、自信和对反馈的判断选择采纳、改写或忽略建议。','PDF p.8'],['作者强调反馈采纳是一种能动性决策，但质性发现不能直接解释为普遍因果效应。','PDF p.11']], contribution: '补充学习者视角，为解释不同反馈效果提供能动性分析框架。', method: '18 名学生的六次任务，结合访谈、屏幕记录和修订历史。', boundary: '质性样本用于解释机制，不适合估计效果大小或普遍比例。' },
  { id: 'P5', short: '反馈时间点与修订投入', title: '反馈时间点与大学生写作修订投入的关系', meta: '虚构示例研究团队 E · 2024 · 15 页 · 交叉对照研究', status: '已精读', summaries: [['研究考察即时与延迟反馈对写作修订投入时间和修订策略的影响。','PDF p.1'],['研究采用交叉任务设计，比较两种反馈时点下的行为日志和文本变化。','PDF p.3'],['42 名学生分别在不同周次接受即时和延迟反馈，任务顺序经过平衡。','PDF p.5'],['即时反馈提高了单位时间内的修订次数，但延迟反馈组出现更多自我检查行为。','PDF p.9'],['作者认为反馈时点会改变修订投入方式，但未报告写作能力的长期保持效果。','PDF p.10']], contribution: '从行为投入角度补充即时反馈研究，提示速度并不等同于深度学习。', method: '42 人交叉对照，结合过程日志、投入时间和文本分析。', boundary: '短期任务样本较小，未测量长期能力与真实课堂持续性。' },
  { id: 'P6', short: 'AI 写作助手与反馈依赖', title: 'AI 写作助手的使用会诱发反馈依赖吗？', meta: '虚构示例研究团队 F · 2025 · 19 页 · 混合方法研究', status: '待复核', summaries: [['研究检验持续使用 AI 写作助手是否改变学生独立发现修改问题的能力。','PDF p.1'],['研究结合使用日志、提示层级分析和后续无协助写作任务评估反馈依赖。','PDF p.3'],['共有 63 名学生参加六周研究，其中高频使用者主要来自直接反馈条件。','PDF p.5'],['直接反馈高频使用者在无协助任务中识别深层结构问题的比例较低。','PDF p.7'],['作者提示需要区分文本改进和学习迁移，但观察性差异仍可能受到原有能力影响。','PDF p.10']], contribution: '提供挑战“反馈越直接越好”的反向证据，强调独立能力评估。', method: '六周混合方法研究，结合日志、文本和无协助后续任务。', boundary: '反馈依赖与原有能力可能混杂，不能作强因果断言。' }
];

const matrixRows = [
  { dimension: '核心观点', tags: ['difference'], cells: [['即时反馈提升修订质量','支持','support','P1·PDF p.8'],['提示式反馈促进深层修订','有保留支持','difference','P2·PDF p.8'],['效果取决于反馈层级','真实差异','difference','P3·PDF p.7'],['采纳是能动性决策','补充解释','support','P4·PDF p.8'],['时效改变投入方式','有保留支持','difference','P5·PDF p.9'],['直接反馈可能形成依赖','相反证据','conflict','P6·PDF p.7']] },
  { dimension: '研究方法', tags: [], cells: [['八周准实验','准实验','support','P1·PDF p.3'],['三组对照加后续任务','对照研究','support','P2·PDF p.6'],['四周随机对照','随机实验','support','P3·PDF p.3'],['访谈与屏幕记录','质性研究','empty','P4·PDF p.4'],['交叉任务设计','交叉对照','support','P5·PDF p.3'],['日志与后续任务','混合方法','support','P6·PDF p.3']] },
  { dimension: '主要结果', tags: ['difference','conflict'], cells: [['内容修订数量增加','正向结果','support','P1·PDF p.8'],['提示组深层修订更多','条件性正向','difference','P2·PDF p.8'],['直接答案组独立表现较弱','结论冲突','conflict','P3·PDF p.7'],['学生选择性地采纳反馈','机制解释','support','P4·PDF p.8'],['延迟反馈自我检查更多','真实差异','difference','P5·PDF p.9'],['高频直接反馈与依赖相关','结论冲突','conflict','P6·PDF p.7']] },
  { dimension: '适用边界', tags: ['review'], cells: [['单课程与单一文体','边界明确','support','P1·PDF p.10'],['同一学期与课程','边界明确','support','P2·PDF p.10'],['短期行为指标','需要复核','review','P3·PDF p.9'],['质性机制解释','不可比','empty','P4·PDF p.11'],['未报告长期保持','证据不足','review','P5·PDF p.10'],['存在能力混杂因素','需要复核','review','P6·PDF p.10']] }
];

const evidenceItems = [
  { kind: '支持', paper: 'P2', title: '提示式反馈促进深层修订', quote: '提示式反馈组产生更多内容级修订，而直接反馈组更多采纳完整替换句。', source: 'P2·PDF p.8', links: ['观点矩阵 · 主要结果', '研究笔记 · 方法设计'] },
  { kind: '反驳', paper: 'P6', title: '直接反馈可能带来依赖', quote: '高频直接反馈使用者在无协助任务中识别深层结构问题的比例较低。', source: 'P6·PDF p.7', links: ['观点矩阵 · 结论冲突'] },
  { kind: '疑问', paper: 'P5', title: '即时与延迟投入的机制是什么？', quote: '延迟反馈组出现更多自我检查行为，这一差异是否解释了后续文本质量？', source: 'P5·PDF p.9', links: ['我的疑问 · 1 条'] },
  { kind: '定义', paper: 'P4', title: '反馈采纳', quote: '反馈采纳是学习者结合目标、自我效能和反馈评价作出的修订决策。', source: 'P4·PDF p.4', links: ['研究笔记 · 理论框架'] }
];

const state = { view: 'home', paperId: 'P2', selectedText: '', evidenceFilter: 'all' };
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const escapeHTML = (value) => String(value).replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]));
let toastTimer;

function showToast(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 3000);
}

function renderPaperList() {
  $('#paper-list').innerHTML = papers.map((paper) => `<li><button class="paper-button ${paper.id === state.paperId ? 'active' : ''}" data-paper="${paper.id}" aria-pressed="${paper.id === state.paperId}"><span class="paper-id">${paper.id}</span><span><span class="paper-title">${escapeHTML(paper.short)}</span><span class="paper-status"><span class="status-dot ${paper.status === '待复核' ? 'warn' : ''}"></span>${paper.status}</span></span></button></li>`).join('');
}

function renderPaper() {
  const paper = papers.find((item) => item.id === state.paperId);
  $('#current-paper-id').textContent = paper.id;
  $('#current-paper-title').textContent = paper.title;
  $('#current-paper-meta').textContent = paper.meta;
  $('#paper-contribution').textContent = paper.contribution;
  $('#paper-method').textContent = paper.method;
  $('#paper-boundary').textContent = paper.boundary;
  $('#pdf-paper-title').textContent = paper.title;
  $('#summary-list').innerHTML = paper.summaries.map(([text, page], index) => `<div class="summary-item"><span class="summary-number">${index + 1}</span><p class="summary-text">${escapeHTML(text)}</p><button class="citation" data-open-pdf="${paper.id}·${page}">${paper.id} · ${page}</button></div>`).join('');
  $('#report-output').hidden = true;
}

function renderMatrix(filter = 'all') {
  $('#matrix-body').innerHTML = matrixRows.map((row, rowIndex) => {
    const visible = filter === 'all' || row.tags.includes(filter) || (filter === 'review' && row.cells.some((cell) => cell[2] === 'review'));
    return `<tr ${visible ? '' : 'hidden'}><th scope="row">${row.dimension}</th>${row.cells.map((cell, colIndex) => `<td data-label="P${colIndex + 1}"><button class="matrix-cell" data-matrix-row="${rowIndex}" data-matrix-col="${colIndex}"><span class="cell-title">${cell[0]}</span><span class="cell-meta"><span class="stance stance-${cell[2] === 'review' ? 'difference' : cell[2]}">${cell[1]}</span><span>证据 1</span></span></button></td>`).join('')}</tr>`;
  }).join('');
}

function renderEvidence() {
  const items = evidenceItems.filter((item) => state.evidenceFilter === 'all' || item.kind === state.evidenceFilter);
  $('#evidence-grid').innerHTML = items.map((item) => `<article class="evidence-card" data-kind="${item.kind}"><div class="evidence-top"><span class="soft-pill">${item.paper} · ${item.kind}</span><span class="relevance">用户证据卡</span></div><h3>${escapeHTML(item.title)}</h3><blockquote class="evidence-quote">“${escapeHTML(item.quote)}”</blockquote><button class="citation" data-open-pdf="${item.source}">${item.source}</button><div class="evidence-links">${item.links.map((link) => `<span class="cell-meta">关联：${escapeHTML(link)}</span>`).join('')}</div></article>`).join('') || '<p class="local-note">该分类下还没有证据卡。</p>';
  $('#evidence-count').textContent = evidenceItems.length;
}

function selectView(view, focusTab = false) {
  state.view = view;
  $('.workspace-header').hidden = view === 'home';
  $$('[data-panel]').forEach((panel) => { panel.hidden = panel.dataset.panel !== view; });
  $$('.nav-item[data-view]').forEach((button) => button.classList.toggle('active', button.dataset.view === view));
  const tabs = $$('[role="tab"]');
  tabs.forEach((tab) => {
    const selected = tab.dataset.view === view;
    tab.setAttribute('aria-selected', String(selected));
    tab.tabIndex = selected || (!tabs.some((item) => item.dataset.view === view) && tab.dataset.view === 'overview') ? 0 : -1;
    if (selected && focusTab) {
      tab.focus();
      tab.scrollIntoView({ block: 'nearest', inline: 'nearest', container: 'nearest' });
    }
  });
  closePanels();
}

function selectPaper(paperId) {
  state.paperId = paperId;
  renderPaperList();
  renderPaper();
  $('#pdf-location').textContent = `${paperId} · PDF p.6`;
}

function openEvidence(label) {
  const match = label.match(/P[1-6]/);
  if (match) selectPaper(match[0]);
  $('#pdf-location').textContent = label;
  selectView('pdf');
  showToast(`已定位到 ${label}（模拟原文高亮）`);
}

function appendMessage(role, text, citations = []) {
  const article = document.createElement('article');
  article.className = `message ${role}`;
  const meta = document.createElement('span');
  meta.className = 'message-meta';
  meta.textContent = role === 'user' ? '你' : '文献 Agent · 已定位证据';
  const paragraph = document.createElement('p');
  paragraph.textContent = text;
  article.append(meta, paragraph);
  citations.forEach((citation) => {
    const button = document.createElement('button');
    button.className = 'citation';
    button.dataset.openPdf = citation;
    button.textContent = citation;
    article.append(button);
  });
  $('#chat-log').append(article);
  $('#chat-log').scrollTop = $('#chat-log').scrollHeight;
}

function getAgentAnswer(question) {
  let answer = '我已根据当前文献包整理相关证据。这个问题需要结合具体论文的研究条件判断，不能直接推广为普遍结论。';
  let citations = [`${state.paperId}·PDF p.6`];
  if (/样本|多少/.test(question)) {
    answer = 'P2 的样本量是 128 名学生，分为提示式反馈、直接反馈和无 AI 反馈三组。样本来自同一门课程，这是结论的重要适用边界。';
    citations = ['P2·PDF p.6'];
  } else if (/差异|冲突|P1 和 P3/.test(question)) {
    answer = 'P1 强调整体修订质量提升，P3 进一步发现这种效果取决于反馈层级：渐进提示组的独立写作表现优于直接答案组。两者对学习效果的定义不同。';
    citations = ['P1·PDF p.8', 'P3·PDF p.7'];
  } else if (/方法|研究设计/.test(question)) {
    answer = 'P2 的三组对照和后续无协助任务最适合作为方法参考；P4 的访谈与屏幕记录可以补充学生为何采纳或忽略反馈的过程证据。';
    citations = ['P2·PDF p.6', 'P4·PDF p.4'];
  } else if (/反对|依赖|相反|直接反馈/.test(question)) {
    answer = 'P6 提供了需要谨慎对待直接反馈的证据：高频使用者在无协助任务中识别深层结构问题的比例较低。但这仍可能受到原有能力影响，不能作强因果断言。';
    citations = ['P6·PDF p.7', 'P3·PDF p.7'];
  }
  return { answer, citations };
}

function askAgent(question) {
  if (!question.trim()) return;
  appendMessage('user', question);
  const { answer, citations } = getAgentAnswer(question);
  appendMessage('assistant', answer, citations);
  openAgent();
}

function appendHomeMessage(role, text, citations = [], showActions = false) {
  const article = document.createElement('article');
  article.className = `home-message ${role}`;
  const meta = document.createElement('span');
  meta.className = 'home-message-meta';
  meta.textContent = role === 'user' ? '你' : 'COSCIENCE · 文献 Agent';
  const paragraph = document.createElement('p');
  paragraph.textContent = text;
  article.append(meta, paragraph);
  citations.forEach((citation) => {
    const button = document.createElement('button');
    button.className = 'citation';
    button.dataset.openPdf = citation;
    button.textContent = citation;
    article.append(button);
  });
  if (showActions) {
    const actions = document.createElement('div');
    actions.className = 'home-view-actions';
    const overview = document.createElement('button');
    overview.className = 'button';
    overview.dataset.view = 'overview';
    overview.textContent = '查看精读结果';
    const matrix = document.createElement('button');
    matrix.className = 'button button-quiet';
    matrix.dataset.view = 'matrix';
    matrix.textContent = '打开观点矩阵';
    actions.append(overview, matrix);
    article.append(actions);
  }
  $('#home-chat-log').append(article);
  $('#home-chat-log').scrollTop = $('#home-chat-log').scrollHeight;
}

function askHome(question) {
  if (!question.trim()) return;
  $('#home-welcome').hidden = true;
  $('#home-task-chips').hidden = true;
  $('#home-footnote').hidden = true;
  $('#home-chat-log').hidden = false;
  $('#home-shell').classList.add('chat-active');
  appendHomeMessage('user', question);
  const { answer, citations } = getAgentAnswer(question);
  appendHomeMessage('assistant', answer, citations, true);
}

function resetHome() {
  $('#home-chat-log').innerHTML = '';
  $('#home-chat-log').hidden = true;
  $('#home-welcome').hidden = false;
  $('#home-task-chips').hidden = false;
  $('#home-footnote').hidden = false;
  $('#home-shell').classList.remove('chat-active');
  $('#home-composer-input').value = '';
  selectView('home');
  $('#home-composer-input').focus();
}

function inspectMatrixCell(rowIndex, colIndex) {
  const row = matrixRows[rowIndex];
  const cell = row.cells[colIndex];
  appendMessage('assistant', `${row.dimension} · P${colIndex + 1}：${cell[0]}。当前判定为“${cell[1]}”，可打开对应原文核验。`, [cell[3]]);
  openAgent();
}

function syncBackdrop() {
  const agentOpen = document.body.classList.contains('agent-open');
  const libraryOpen = document.body.classList.contains('library-open');
  $('#agent-panel').inert = !agentOpen;
  $('#library-panel').inert = window.innerWidth <= 760 && !libraryOpen;
  $('#agent-toggle').setAttribute('aria-expanded', String(agentOpen));
  $('#library-toggle').setAttribute('aria-expanded', String(libraryOpen));
  $('#backdrop').hidden = window.innerWidth > 1050 || !(agentOpen || libraryOpen);
}

function openAgent() {
  document.body.classList.add('agent-open');
  document.body.classList.remove('library-open');
  syncBackdrop();
}

function closePanels() {
  document.body.classList.remove('agent-open', 'library-open');
  syncBackdrop();
}

document.addEventListener('click', (event) => {
  const viewButton = event.target.closest('[data-view]');
  if (viewButton) selectView(viewButton.dataset.view);
  const paperButton = event.target.closest('[data-paper]');
  if (paperButton) selectPaper(paperButton.dataset.paper);
  const evidenceButton = event.target.closest('[data-open-pdf]');
  if (evidenceButton) openEvidence(evidenceButton.dataset.openPdf);
  const matrixCell = event.target.closest('[data-matrix-row]');
  if (matrixCell) inspectMatrixCell(Number(matrixCell.dataset.matrixRow), Number(matrixCell.dataset.matrixCol));
  const homeQuestionButton = event.target.closest('[data-home-question]');
  if (homeQuestionButton) askHome(homeQuestionButton.dataset.homeQuestion);
  const questionButton = event.target.closest('[data-question]');
  if (questionButton) askAgent(questionButton.dataset.question);
});

$$('[role="tab"]').forEach((tab) => tab.addEventListener('keydown', (event) => {
  const tabs = $$('[role="tab"]');
  const current = tabs.indexOf(tab);
  let next = current;
  if (event.key === 'ArrowRight') next = (current + 1) % tabs.length;
  else if (event.key === 'ArrowLeft') next = (current - 1 + tabs.length) % tabs.length;
  else if (event.key === 'Home') next = 0;
  else if (event.key === 'End') next = tabs.length - 1;
  else return;
  event.preventDefault();
  selectView(tabs[next].dataset.view, true);
}));

$('#home-composer-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const input = $('#home-composer-input');
  askHome(input.value);
  input.value = '';
  input.focus();
});
$('#home-composer-input').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    if (event.isComposing || event.keyCode === 229) return;
    $('#home-composer-form').requestSubmit();
  }
});
$('#new-task').addEventListener('click', resetHome);
$('#home-attach').addEventListener('click', () => $('#pdf-input').click());

$('#composer-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const input = $('#composer-input');
  askAgent(input.value);
  input.value = '';
  input.focus();
});
$('#composer-input').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault();
    if (event.isComposing || event.keyCode === 229) return;
    $('#composer-form').requestSubmit();
  }
});

$$('[data-matrix-filter]').forEach((button) => button.addEventListener('click', () => {
  $$('[data-matrix-filter]').forEach((item) => { item.classList.toggle('active', item === button); item.setAttribute('aria-pressed', String(item === button)); });
  renderMatrix(button.dataset.matrixFilter);
}));
$$('[data-evidence-filter]').forEach((button) => button.addEventListener('click', () => {
  state.evidenceFilter = button.dataset.evidenceFilter;
  $$('[data-evidence-filter]').forEach((item) => { item.classList.toggle('active', item === button); item.setAttribute('aria-pressed', String(item === button)); });
  renderEvidence();
}));
$$('[data-question-filter]').forEach((button) => button.addEventListener('click', () => {
  const filter = button.dataset.questionFilter;
  $$('[data-question-filter]').forEach((item) => { item.classList.toggle('active', item === button); item.setAttribute('aria-pressed', String(item === button)); });
  $$('#question-list .question-card').forEach((card) => { card.hidden = filter !== 'all' && card.dataset.status !== filter; });
}));

function captureSelection() {
  const selection = window.getSelection();
  if (!selection || selection.isCollapsed || !$('#pdf-page').contains(selection.anchorNode)) return;
  const text = selection.toString().trim();
  if (text.length < 5) return;
  state.selectedText = text;
  $('#selection-label').textContent = `已选中 ${text.length} 个字符`;
  $('#selection-actions').hidden = false;
}
$('#pdf-page').addEventListener('mouseup', captureSelection);
$('#pdf-page').addEventListener('keyup', captureSelection);
$('#ask-selection').addEventListener('click', () => {
  $('#composer-input').value = `请解释这段原文：“${state.selectedText.slice(0, 100)}”`;
  openAgent();
  $('#composer-input').focus();
});
$('#explain-selection').addEventListener('click', () => {
  appendMessage('user', `请解释这段原文：“${state.selectedText.slice(0, 100)}”`);
  appendMessage('assistant', '这段原文的核心是区分反馈呈现方式与学习效果。最终文本变得更好，不一定代表学生已经能够独立完成同样的修订。', [`${state.paperId}·PDF p.6`]);
  openAgent();
});
$('#save-selection').addEventListener('click', () => {
  evidenceItems.push({ kind: '疑问', paper: state.paperId, title: '从 PDF 选区保存的证据', quote: state.selectedText, source: `${state.paperId}·PDF p.6`, links: ['用户选区 · 待分类笔记'] });
  renderEvidence();
  $('#selection-actions').hidden = true;
  showToast('已保存为用户证据卡，未调用模型');
});
$('#show-selection-help').addEventListener('click', () => showToast('选中下方 PDF 文本，即可解释、追问或存为证据卡'));

$('#generate-report').addEventListener('click', () => $('#report-dialog').showModal());
$('#report-dialog-close').addEventListener('click', () => $('#report-dialog').close());
$('#confirm-report').addEventListener('click', () => {
  const paper = papers.find((item) => item.id === state.paperId);
  $('#report-paper-title').textContent = paper.title;
  $('#report-argument').textContent = `${paper.summaries[0][0]} ${paper.summaries[3][0]} 报告将作者原文与 Agent 的归纳分开呈现。`;
  $('#report-output').hidden = false;
  selectView('overview');
  requestAnimationFrame(() => $('#report-output').scrollIntoView({ behavior: 'smooth', block: 'start' }));
  showToast(`已按“${$('#report-focus').value}”生成演示精读报告`);
});
$('#report-close').addEventListener('click', () => { $('#report-output').hidden = true; });
$('#task-open').addEventListener('click', () => $('#task-dialog').showModal());
$('#settings-open').addEventListener('click', () => $('#settings-dialog').showModal());
['#template-open', '#template-open-2'].forEach((selector) => $(selector).addEventListener('click', () => $('#template-dialog').showModal()));
$('#save-template').addEventListener('click', () => showToast('已保存为“教育研究模板 v3”，原结果未被覆盖'));
$('#save-settings').addEventListener('click', () => { $('#api-key').value = ''; showToast('设置已保存（演示不保存凭据）'); });
$('#diagnose-button').addEventListener('click', () => {
  if (!$('#understanding-input').value.trim()) { showToast('请先输入自己的理解'); return; }
  $('#diagnosis-output').hidden = false;
});

$('#export-demo').addEventListener('click', () => {
  const payload = { project: 'AI 反馈与大学生写作修订', demo: true, papers, matrix: matrixRows, evidence: evidenceItems };
  const url = URL.createObjectURL(new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'coscience-demo.json';
  link.click();
  URL.revokeObjectURL(url);
  showToast('演示结果已导出为 JSON');
});
$('#pdf-input').addEventListener('change', (event) => showToast(`已选择 ${event.target.files.length} 个文件；静态原型不会上传或解析`));

$('#library-toggle').addEventListener('click', () => { document.body.classList.toggle('library-open'); document.body.classList.remove('agent-open'); syncBackdrop(); });
$('#agent-toggle').addEventListener('click', openAgent);
$('#agent-close').addEventListener('click', closePanels);
$('#backdrop').addEventListener('click', closePanels);
document.addEventListener('keydown', (event) => { if (event.key === 'Escape' && !$('dialog[open]')) closePanels(); });
window.addEventListener('resize', () => { if (window.innerWidth > 1050) closePanels(); else syncBackdrop(); });

$$('[data-panel]').forEach((panel) => panel.setAttribute('role', 'tabpanel'));
renderPaperList();
renderPaper();
renderMatrix();
renderEvidence();
selectView('home');
syncBackdrop();
if (window.innerWidth > 720) $('#home-composer-input').focus();
