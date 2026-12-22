/* 轻量国际化：data-i18n 文案外置，中文默认，英文可选。
 *
 * 用法：
 *   <span data-i18n="nav.experiments">实验</span>
 *   <input data-i18n-ph="settings.apiKeyPlaceholder" placeholder="...">
 *   JS 中取文案：I18n.t('status.running')
 *
 * 语言偏好存 localStorage(rekit-lang)，切换时派发 i18n:change 事件，
 * 动态渲染的界面（状态徽章等）监听该事件即可重绘。
 */
(function (global) {
  'use strict';

  var DICT = {
    'zh-CN': {
      'nav.home': '工作台',
      'home.enter': '进入实验台',
      'home.projects': '项目管理',
      'home.guide': '使用指南',
      'home.hero.eyebrow': 'Research pipeline · 研究流水线',
      'home.hero.title': '实验工作台',
      'home.hero.sub': '写清楚你的想法，系统会拆方案、写代码、部署运行，跑完自动给出结论。',
      'home.hero.create': '＋ 新建实验',
      'home.stat.experiments': '实验',
      'home.stat.running': '进行中',
      'home.stat.done': '已完成',
      'home.stat.servers': '服务器',
      'home.llm.ok': 'LLM 已配置',
      'home.llm.missing': 'LLM 未配置',
      'home.card.noRun': '还没有运行',
      'home.landing.eyebrow': 'Research Experiment Assistant · 科研实验助手',
      'home.landing.title1': '把创新点交给它，',
      'home.landing.title2': '剩下的实验它替你盯着。',
      'common.total': '共',
      'common.seconds': '秒',
      'home.alert.failed': '最近有',
      'home.alert.suffix': '次运行未正常完成',
      'home.timeline.recent': '最近',
      'common.runs': '次运行',
      'common.items': '项',
      'common.loading': '加载中…',
      'common.records': '条',
      'projects.total': '个项目',
      'projects.cards': '张卡片',
      'project.created': '创建于',
      'settings.pending': '待配置',
      'settings.polling': '轮询',
      'settings.stall': '卡死提醒',
      'settings.repos': '个仓库配置',
      'settings.reposHint': '用于推送实验代码快照',
      'profile.complete': '资料完成',
      'common.hosts': '台',
      'common.repos': '个仓库',
      'common.accounts': '个账号',
      'common.platformAccounts': '个平台账号',
      'common.accountManageHint': '添加 / 删除账号与角色',
      'common.enabled': '已启用',
      'common.defaultOff': '默认关闭',
      'common.skills': '个技能',
      'common.proposals': '提案',
      'common.pendingReview': '待审',
      'common.researcher': '科研工作者',
      'common.noAffiliation': '未填写单位 / 实验室',
      'settings.configured': '已配置',
      'settings.notConfigured': '未配置',
      'settings.connected': '已接入',
      'settings.ruleMode': '规则模式',
      'settings.llmConnected': '已接入大模型',
      'settings.ruleModeLong': '规则模式（未接入大模型）',
      'settings.temperature': '温度',
      'settings.enabled': '已开启',
      'settings.disabled': '未开启',
      'settings.pushHint': '完成 / 失败 / 判据未通过推送',
      'settings.notRun': '未运行',
      'exp.successLabel': '成功：',
      'exp.failureLabel': '失败：',
      'project.experiments': '项目内实验',
      'home.batchCompare': '批量实验对比',
      'home.personalProject': '个人项目',
      'settings.kaka': '卡卡',
      'settings.monitor': '监控',
      'settings.pollingInterval': '轮询间隔',
      'settings.repoConfigs': '仓库配置',
      'settings.notify': '通知',
      'settings.aiEval': 'AI 评测',
      'settings.regressionPassRate': '回归通过率',
      'settings.aiSandbox': 'AI 沙箱',
      'settings.toolAuditRecords': '工具调用记录',
      'settings.accounts': '账号',
      'settings.closed': '已关闭',
      'settings.preferTopVenues': '优先 CCF-A / 中科院一区',
      'settings.byRelevance': '按相关度',
      'settings.unlimited': '不限',
      'nav.projects': '项目',
      'nav.experiments': '实验',
      'nav.calendar': '日历',
      'calendar.title': '实验日历',
      'calendar.monthPlan': '本月计划',
      'calendar.monthDone': '完成',
      'calendar.rate': '完成率',
      'calendar.hours': '预计工时',
      'calendar.today': '回到今天',
      'calendar.new': '＋ 新建计划',
      'calendar.hint': '点空白处新建，点条目编辑；改日期即可顺延。',
      'calendar.w1': '一',
      'calendar.w2': '二',
      'calendar.w3': '三',
      'calendar.w4': '四',
      'calendar.w5': '五',
      'calendar.w6': '六',
      'calendar.w7': '日',
      'calendar.newTitle': '新建计划',
      'calendar.editTitle': '编辑计划',
      'calendar.reset': '清空',
      'calendar.f.title': '标题',
      'calendar.f.date': '日期',
      'calendar.f.project': '关联项目',
      'calendar.f.exp': '关联实验',
      'calendar.f.hours': '预计工时',
      'calendar.f.status': '状态',
      'calendar.f.note': '备注（完成结果 / 没做的原因）',
      'calendar.f.none': '不关联',
      'calendar.st.planned': '计划中',
      'calendar.st.doing': '进行中',
      'calendar.st.done': '已完成',
      'calendar.st.skipped': '已跳过',
      'calendar.save': '保存',
      'calendar.delete': '删除',
      'calendar.statsTitle': '本月情况',
      'calendar.overdueTitle': '逾期未完成',
      'calendar.none': '没有逾期，保持住。',
      'calendar.errTitle': '请填写计划标题',
      'calendar.errDate': '请选择日期',
      'calendar.saved': '已保存',
      'calendar.confirmDelete': '删除这条计划？',
      'calendar.deleted': '已删除',
      'nav.hosts': '服务器',
      'nav.friends': '好友',
      'pod.title': '好友 · 助手',
      'pod.titleFull': '好友 · SuperAgent · 卡卡',
      'pod.collapse': '收起',
      'pod.expand': '展开好友与助手',
      'wx.title': '好友',
      'wx.sub': '聊天 · 分享',
      'wx.ext': '新窗口',
      'wx.close': '关闭',
      'nav.knowledge': '知识库',
      'nav.terminal': '终端',
      'nav.profile': '个人主页',
      'nav.settings': '设置',
      'nav.logout': '退出',
      'nav.admin': '运营',
      'nav.intro': '介绍',
      'nav.list': '列表',
      'account.menu': '账号',
      'account.security': '账号安全',
      'account.trash': '回收站',
      'kn.title': '知识库',
      'kn.sub': '跨项目检索结论与失败经验；只显示你有权限的项目。',
      'kn.conclusions': '结论检索',
      'kn.conclusionsHint': '全部项目 · 支持标签与指标反查',
      'kn.qPh': '关键词：数据增强、学习率、OOM…',
      'kn.tagPh': '标签',
      'kn.metricPh': '指标名',
      'kn.search': '检索',
      'kn.emptyHint': '输入关键词后回车检索；留空则列出最近的结论。',
      'kn.failures': '失败知识库',
      'kn.failuresHint': '按报错类型聚合 · 看「同类失败后来有没有修好」',
      'kn.loading': '加载中…',
      'kn.searching': '检索中…',
      'kn.noResults': '没有匹配的结论。换个关键词，或去项目页里先沉淀几条结论卡。',
      'kn.searchFailed': '检索失败',
      'kn.noFailures': '还没有带诊断的失败记录。运行失败后系统会自动诊断并归类，这里就长出来了。',
      'kn.loadFailed': '加载失败',
      'kn.stale': '依据已失效',
      'kn.staleTitle': '引用的 run 已不存在',
      'kn.basis': '依据',
      'kn.recent': '最近实例',
      'kn.willFix': '下次能修好',
      'kn.fixed': '已修好',
      'brand.name': '科研实验助手',
      'footer.local': '本地运行 · 仅监听 127.0.0.1 · 数据存于 data/',
      'a11y.skip': '跳到主要内容',
      'a11y.langSwitch': '切换语言 / Switch language',
      'admin.enOnly': '运营看板部分长尾说明仍为中文（EN beta，逐步补齐）。',
      'status.draft': '待开始',
      'status.planned': '方案就绪',
      'status.coded': '代码就绪',
      'status.running': '运行中',
      'status.uploading': '上传中',
      'status.setup': '配置环境',
      'status.pending': '等待中',
      'status.done': '已完成',
      'status.finished': '已完成',
      'status.failed': '失败',
      'status.lost': '失联',
      'status.stopped': '已停止',
      'status.unknown': '未知',
      'common.retry': '重试',
      'common.close': '关闭',
      'common.save': '保存',
      'common.cancel': '取消',
      'auth.login': '登录',
      'auth.register': '注册并进入',
      'auth.registerLink': '还没有账号？注册账号 →',
      'auth.hasAccount': '已有账号？',
      'auth.backToLogin': '返回登录',
      'report.title': '实验报告',
      'report.back': '← 返回实验',
      'report.print': '打印 / 另存为 PDF',
      'report.tex': 'LaTeX',
      'report.pdf': 'PDF（需服务器 pandoc）',
      'report.style': '投稿模板',
      'terminal.readonly': '只读观察',
      'terminal.modeShell': '命令行',
      'terminal.modeShellTitle': '命令行模式',
      'terminal.modeFiles': '文件',
      'terminal.modeFilesTitle': '文件查看模式：左侧资源管理器 + 右侧卡卡',
      'terminal.fmExplorer': '资源管理器',
      'terminal.fmUp': '上级目录',
      'terminal.fmRefresh': '刷新目录',
      'terminal.fmCopy': '复制文件路径',
      'terminal.fmAsk': '带着这个文件问卡卡',
      'terminal.fmReload': '重新读取文件',
      'terminal.fmNoFile': '未选择文件',
      'terminal.fmHint': '从左侧选择一个文件查看内容',
      'terminal.fmLoading': '正在读取…',
      'terminal.fmLoadFail': '读取失败',
      'terminal.fmEmptyDir': '空目录',
      'terminal.fmEmptyFile': '（空文件）',
      'terminal.fmLines': '行',
      'terminal.fmTruncated': '仅显示前 200 行',
      'terminal.fmShowHidden': '显示隐藏项',
      'terminal.fmHideHidden': '隐藏点文件',
      'terminal.fmSearchPh': '按名称或路径搜索…',
      'terminal.fmSearchAria': '搜索文件',
      'terminal.fmSearchClear': '清除搜索',
      'terminal.fmSearchHint': '自动跳过 .git、node_modules、虚拟环境等大目录',
      'terminal.fmSearching': '搜索中…',
      'terminal.fmSearchFail': '搜索失败',
      'terminal.fmSearchEmpty': '没有找到匹配的文件',
      'terminal.fmSearchEmptyShort': '无匹配项',
      'terminal.fmSearchIncomplete': '没有找到匹配项，搜索已提前结束',
      'terminal.fmSearchCount': '找到 {n} 项',
      'terminal.fmSearchShown': '显示前 {n} 项',
      'terminal.fmSearchPartial': '已跳过依赖 / 缓存大目录，结果可能不完整',
      'terminal.fmHiddenCount': '已隐藏 {n} 项 · 点击显示',
      'terminal.fmToggleView': '切换预览 / 源码',
      'terminal.fmViewSource': '源码',
      'terminal.fmViewPreview': '预览',
      'terminal.fmWrap': '自动换行',
      'terminal.fmLoadMore': '加载更多',
      'terminal.fmRetry': '重试',
      'terminal.fmReadOnlyHint': '只读预览 · 可复制内容',
      'terminal.fmCopyContent': '复制内容',
      'terminal.fmContentCopied': '内容已复制',
      'terminal.fmCopyFail': '复制失败，请手动选择文本',
      'terminal.fmPlainText': '纯文本',
      'terminal.fmKindImage': '图片',
      'terminal.fmKindBinary': '二进制',
      'terminal.fmImageFail': '图片无法显示，可能不是有效的图片文件',
      'terminal.fmZoom': '图片缩放',
      'terminal.fmZoomFit': '适应宽度',
      'terminal.fmZoomFitShort': '适应',
      'terminal.fmZoomIn': '放大',
      'terminal.fmZoomOut': '缩小',
      'terminal.fmBinaryTitle': '暂不支持预览此类型文件',
      'terminal.fmBinaryHint': '这是一个二进制或未支持预览的文件格式，可下载后用本地应用打开。',
      'terminal.fmTableCut': '仅显示前 1000 行 / 100 列',
      'terminal.fmJsonFormatted': '已格式化',
      'terminal.fmJsonInvalid': '不是合法 JSON，按原文显示',
      'terminal.fmCopied': '路径已复制',
      'terminal.fmUpload': '上传文件到当前目录',
      'terminal.fmDropHint': '松开上传到当前目录',
      'terminal.fmDownload': '下载',
      'terminal.fmCd': '在终端打开所在目录',
      'terminal.fmReadOnly': '只读会话不能上传',
      'terminal.fmPickFirst': '先在左侧选一个文件',
      'terminal.fmPreviewFail': '这个文件没法预览，卡卡也拿不到内容',
      'terminal.fmRwOff': '文件操作已关闭：只能下载、上传、在终端打开目录',
      'terminal.fmRwOn': '文件操作已开启：可删除、编辑文件',
      'terminal.fmRwOnToast': '已开启：可删除、编辑文件',
      'terminal.fmRwOffToast': '已关闭：仅可下载、上传、在终端打开目录',
      'terminal.fmRwNeedOn': '先开启文件操作（左侧的锁）',
      'terminal.fmRwReadOnly': '只读会话不能开启文件操作',
      'terminal.fmDelete': '删除',
      'terminal.fmDeleteDir': '删除目录（含全部内容）',
      'terminal.fmDeleteConfirm': '确定删除 ',
      'terminal.fmDelDirConfirm': '确定删除目录 ',
      'terminal.fmDelDirConfirm2': '再确认一次：',
      'terminal.fmDeleteFail': '删除失败',
      'terminal.fmDeleted': '已删除',
      'terminal.fmEdit': '编辑这个文件',
      'terminal.fmEditHint': '保存后直接覆盖远端文件',
      'terminal.fmCancel': '取消',
      'terminal.fmSave': '保存',
      'terminal.fmSaved': '已保存',
      'terminal.fmSaveFail': '保存失败',
      'terminal.fmKaka': '卡卡 · 文件助手',
      'terminal.fmKakaClear': '清空对话',
      'terminal.fmKakaRefresh': '刷新任务',
      'terminal.fmKakaHint': '问卡卡问题，或直接交代要在这台机器上做的事。涉及服务器的操作会先拆成步骤，每条命令都要你点「执行」才会跑。',
      'terminal.fmKakaPh': '问卡卡问题，或让它在这台机器上做事…',
      'terminal.fmKakaInputAria': '问卡卡或交代任务',
      'terminal.fmKakaRo': '只读观察模式：可以问卡卡问题，不能派发任务。',
      'terminal.fmKakaSend': '发送',
      'terminal.fmTagTask': '任务',
      'terminal.fmTaskFold': '收起步骤',
      'terminal.fmTaskUnfold': '展开步骤',
      'terminal.fmThinking': '卡卡正在看…',
      'terminal.fmRule': '规则',
      'terminal.fmFail': '请求失败',
      'terminal.fmAskSummary': '总结这个文件',
      'terminal.fmAskError': '这个报错怎么修',
      'terminal.fmAskRisk': '有什么风险',
      'terminal.fmAskPrompt': '请分析这个文件：它在做什么，有没有明显问题？',
      'terminal.fmQSummary': '总结这个文件在做什么，有哪些明显问题',
      'terminal.fmQError': '文件里出现的报错 / 异常怎么修？给出具体改法',
      'terminal.fmQRisk': '这段代码运行前有哪些风险要注意？',
      'terminal.sideToggle': '侧边栏',
      'terminal.reconnect': '重连',
      'terminal.switchHost': '切换服务器',
      'terminal.retry': '重新连接',
      'terminal.sideTabs': '侧边栏',
      'terminal.tabStats': '监控',
      'terminal.paneStats': '资源监控',
      'terminal.paneFiles': '文件浏览',
      'terminal.paneUpload': '文件上传',
      'terminal.paneProcs': '运行进程',
      'terminal.paneCmds': '命令片段',
      'terminal.refresh': '刷新',
      'terminal.cpu': 'CPU',
      'terminal.memory': '内存',
      'terminal.disk': '磁盘',
      'terminal.cores': '核',
      'terminal.load': '负载',
      'terminal.free': '可用',
      'terminal.util': '利用率',
      'terminal.vram': '显存',
      'terminal.noGpu': '未检测到 GPU',
      'terminal.updated': '更新于',
      'terminal.statFail': '采集失败',
      'terminal.uploadHint': '点击选择文件，或拖拽到这里',
      'terminal.uploadSub': '上传到主机主目录（~）',
      'terminal.uploadPath': '目标子目录（可选，相对于主目录 ~）',
      'terminal.uploadPathPh': '例如 datasets',
      'terminal.uploadBtn': '开始上传',
      'terminal.uploading': '上传中…',
      'terminal.uploadFail': '上传失败',
      'terminal.signing': '连接中…',
      'terminal.ticketFail': '票据获取失败',
      'terminal.ticketErr': '无法获取终端票据',
      'terminal.connected': '已连接',
      'terminal.connRo': '已连接（只读）',
      'terminal.roNotice': '只读观察模式：输入已禁用',
      'terminal.connFail': '连接失败',
      'terminal.ended': '会话已结束',
      'terminal.endedHint': '远程会话已结束。点「重新连接」开一个新会话。',
      'terminal.disconnected': '已断开',
      'terminal.reconnecting': '重连中…',
      'terminal.disconnectHint': '连接已断开。可能是网络中断，或服务器主动关闭了会话。',
      'terminal.sideToggleTitle': '展开/收起侧边栏',
      'terminal.sideClose': '收起侧边栏',
      'terminal.fontMinus': '缩小字号',
      'terminal.fontPlus': '放大字号',
      'terminal.tabProcs': '进程',
      'terminal.tabCmds': '命令',
      'terminal.loading': '加载中…',
      'terminal.fileFail': '加载失败',
      'terminal.fileEmpty': '目录为空',
      'terminal.newName': '新文件名',
      'terminal.operationFail': '操作失败',
      'terminal.deleteTitle': '删除文件',
      'terminal.deleteDirHint': '目录及其中所有内容将被删除：',
      'terminal.deleteHint': '确定删除：',
      'terminal.deleteConfirm': '确认删除',
      'terminal.deleted': '已删除',
      'terminal.noProcs': '未发现相关进程',
      'terminal.kill': '终止',
      'terminal.killConfirm': '输入要终止的 PID 以确认',
      'terminal.killPidHint': '目标 PID：',
      'terminal.pidMismatch': 'PID 不一致，已取消',
      'terminal.killed': '已终止',
      'terminal.builtinCmds': '常用命令',
      'terminal.customCmds': '自定义命令',
      'terminal.cmdNamePh': '名称',
      'terminal.cmdValuePh': '命令',
      'terminal.cmdAdd': '添加',
      'terminal.noCustomCmd': '还没有自定义命令',
      'terminal.cmdWorkdir': '进入工作目录',
      'terminal.cmdGpuWatch': 'GPU 占用',
      'terminal.cmdDiskUsage': '磁盘占用',
      'terminal.cmdPyEnv': 'Python 环境',
      'terminal.tabExp': '实验',
      'terminal.tabEnv': '环境',
      'terminal.tabFwd': '转发',
      'terminal.tabSess': '会话',
      'terminal.paneExp': '实验联动与日志',
      'terminal.paneEnv': '环境快照',
      'terminal.paneFwd': '端口转发',
      'terminal.paneSess': '会话录制',
      'terminal.tabAgent': '智能体',
      'terminal.paneAgent': '智能体执行',
      'terminal.agentPh': '例：看看 /data 还剩多少空间，把 30 天前的旧日志清掉',
      'terminal.agentHint': '智能体只负责拆解和准备命令，每条都要你点「执行」才会真正跑；「拒绝」会让它换个思路重排。',
      'terminal.agentRoNotice': '只读观察模式：不能派发任务。',
      'terminal.agentStart': '交给智能体',
      'terminal.agentCancel': '取消任务',
      'terminal.agentFiles': '文件',
      'terminal.agentModalTitle': '这一步要动服务器',
      'terminal.agentModalHint': '本地扫描没发现明显风险，仍请确认路径与后果。',
      'terminal.agentModalNote': '说明原因（可选）',
      'terminal.agentModalNotePh': '例：这批日志还要留着对比',
      'terminal.agentSkip': '跳过',
      'terminal.agentReject': '拒绝',
      'terminal.agentApprove': '执行',
      'terminal.agentSt_planning': '规划中',
      'terminal.agentSt_running': '执行中',
      'terminal.agentSt_awaiting': '等你确认',
      'terminal.agentSt_pending': '待执行',
      'terminal.agentSt_approved': '已批准',
      'terminal.agentSt_rejected': '已拒绝',
      'terminal.agentSt_skipped': '已跳过',
      'terminal.agentSt_done': '完成',
      'terminal.agentSt_failed': '失败',
      'terminal.agentSt_cancelled': '已取消',
      'terminal.agentHigh': '高危',
      'terminal.agentMedium': '中危',
      'terminal.agentDecide': '处理这一步',
      'terminal.agentReady': '就绪',
      'terminal.agentNoLLM': '未配置 LLM，无法规划',
      'terminal.agentLoadFail': '加载失败',
      'terminal.agentEmpty': '还没有任务。写个目标交给它。',
      'terminal.agentStarted': '任务已创建，正在规划步骤',
      'terminal.agentCancelled': '任务已取消',
      'terminal.agentApproved': '已放行，正在执行',
      'terminal.agentRejected': '已拒绝，智能体重新规划',
      'terminal.agentSkipped': '已跳过，继续下一步',
      'terminal.agentGoalShort': '目标太短，至少 4 个字',
      'terminal.agentPlanningHint': '正在拆解目标…',
      'terminal.agentAskFile': '看看这个文件是做什么的：',
      'terminal.agentAskDir': '看看这个目录里有什么：',
      'terminal.agentUseFile': '带上当前文件',
      'terminal.agentUseFileTitle': '把当前目录或选中的文件写进目标框',
      'terminal.agentFilesEmpty': '空目录',
      'terminal.agentRiskHigh': '高危命令：在下面输入 yes 才能执行。',
      'terminal.agentRiskWhy': '本地扫描提示：',
      'terminal.agentRiskNone': '本地扫描没发现明显风险，仍请确认路径与后果。',
      'terminal.newSession': '新建会话',
      'terminal.newSessionTitle': '新建会话',
      'terminal.newSessionRo': '只读',
      'terminal.newSessionRoTitle': '新建只读观察会话',
      'terminal.session': '会话',
      'terminal.roSession': '只读会话',
      'terminal.renameSession': '重命名会话',
      'terminal.sessionName': '会话名称',
      'terminal.tooManySessions': '最多同时开 6 个会话',
      'terminal.search': '搜索',
      'terminal.searchTitle': '在当前会话缓冲里搜索',
      'terminal.searchPh': '在当前会话里搜索…',
      'terminal.record': '录制',
      'terminal.recordTitle': '录制当前会话到服务器留档',
      'terminal.recording': '录制中',
      'terminal.export': '导出',
      'terminal.exportTitle': '把当前会话文本导出到本地',
      'terminal.exportEmpty': '当前会话还没有内容',
      'terminal.notConnected': '还没连上，先等连接成功',
      'terminal.recStopped': '录制已停止',
      'terminal.emptyDir': '空目录',
      'terminal.emptyFile': '（空文件）',
      'terminal.uploaded': '已上传',
      'terminal.askTitle': '问卡卡',
      'terminal.askPh': '例如：哪张卡现在空着 / 统计当前目录最大的文件',
      'terminal.askBtn': '生成命令',
      'terminal.askClear': '清空',
      'terminal.askBusy': '卡卡思考中…',
      'terminal.askNeedQ': '先说一下你想干什么',
      'terminal.askNoCmd': '这个问题不好翻译成命令',
      'terminal.askInsert': '插入终端',
      'terminal.askMultiline': '多行已合并为一行，确认后再按 Enter 执行',
      'terminal.askHighTitle': '高危命令，确认插入？',
      'terminal.askHighMsg': '命令只会被放进终端输入行，不会自动执行；按 Enter 才会真正运行。',
      'terminal.askHighMsg2': '请逐字核对路径与参数，尤其是删除、覆盖类操作',
      'terminal.askHighOk': '插入',
      'terminal.askCancel': '取消',
      'terminal.askCopy': '复制',
      'terminal.askAlts': '备选',
      'terminal.copied': '已复制',
      'terminal.copyFail': '复制失败',
      'terminal.cmdEmpty': '先填命令内容',
      'terminal.showCmd': '命令',
      'terminal.killTitle': '终止远程进程',
      'terminal.killWarn1': '进程会被 kill -TERM，未保存的中间结果可能丢失',
      'terminal.killWarn2': '如果它正在写 run.log，日志会就此中断',
      'terminal.killFail': '终止失败',
      'terminal.procFail': '进程扫描失败',
      'terminal.noProc': '没有扫到手动运行的 Python 脚本',
      'terminal.showProcs': '占用进程',
      'terminal.hideProcs': '收起进程',
      'terminal.gpuFree': '空闲：无计算进程',
      'terminal.gpuFail': 'GPU 进程采集失败',
      'terminal.noExp': '这台机器上还没有实验运行记录',
      'terminal.runsUnit': '次',
      'terminal.openExp': '打开实验详情',
      'terminal.allExps': '全部实验 ↗',
      'terminal.noRun': '没有运行记录',
      'terminal.viewLog': '日志',
      'terminal.runLog': '运行',
      'terminal.runRunning': '运行中',
      'terminal.runOk': '成功',
      'terminal.runFail': '失败',
      'terminal.runKilled': '已终止',
      'terminal.runCancel': '已取消',
      'terminal.runPending': '等待中',
      'terminal.runUploading': '上传中',
      'terminal.runSetup': '准备环境',
      'terminal.runFinished': '已完成',
      'terminal.runLost': '已失联',
      'terminal.logKwPh': '高亮关键字',
      'terminal.logPause': '暂停',
      'terminal.logResume': '继续',
      'terminal.logPaused': '已暂停',
      'terminal.logMissing': '还没有 run.log',
      'terminal.logEmpty': '（还没有输出）',
      'terminal.envLabelPh': '快照备注（可空）',
      'terminal.envSnap': '抓取环境',
      'terminal.envSnapping': '采集中…',
      'terminal.envSnapOk': '环境已快照',
      'terminal.envDiff': '对比',
      'terminal.envPick': '选中用于对比',
      'terminal.envPicked': '已选',
      'terminal.envMax2': '最多对比两个快照',
      'terminal.noEnvSnap': '还没有快照，点上面「抓取环境」',
      'terminal.detail': '详情',
      'terminal.raw': '原始',
      'terminal.del': '删除',
      'terminal.pkgs': '个包',
      'terminal.moreLines': '只显示前 60 行，完整内容请导出',
      'terminal.envDelTitle': '删除环境快照',
      'terminal.envDelWarn': '快照入库的依赖清单会被删除，不影响远端环境',
      'terminal.diffAdded': '新增',
      'terminal.diffRemoved': '移除',
      'terminal.diffChanged': '版本变化',
      'terminal.diffSame': '依赖没有差异',
      'terminal.fwdRemote': '远程端口',
      'terminal.fwdLocal': '本地端口（留空自动分配）',
      'terminal.fwdAdd': '开始转发',
      'terminal.fwdTip': '只监听本机 127.0.0.1：远端 TensorBoard / Jupyter 可直接在本机浏览器打开。',
      'terminal.fwdConns': '连接',
      'terminal.fwdKnownTitle': '常见端口（点击填入）',
      'terminal.fwdKnownAs': '识别为',
      'terminal.fwdProbe': '识别路径',
      'terminal.fwdProbeOk': '已识别服务路径',
      'terminal.fwdProbeFailed': '未识别到服务路径，确认服务已在远端启动',
      'terminal.fwdStop': '停止',
      'terminal.fwdStopped': '已停止转发',
      'terminal.fwdOk': '已开始转发',
      'terminal.fwdPortErr': '远程端口需在 1-65535 之间',
      'terminal.noFwd': '还没有转发规则',
      'terminal.recSearchPh': '搜索录制内容（关键字）',
      'terminal.recSearch': '搜索',
      'terminal.noRec': '还没有录制，点上方「录制」开始',
      'terminal.recNoHit': '没有匹配的录制内容',
      'terminal.recHits': '处命中',
      'terminal.recEmpty': '（录制为空）',
      'terminal.recMoreHits': '命中太多，只显示前 200 条',
      'terminal.recDelTitle': '删除录制',
      'terminal.recDelWarn': '录制文件与索引会一起删除，无法恢复',
      'terminal.view': '查看',
      'terminal.download': '下载'
    },
    en: {
      'nav.home': 'Home',
      'home.enter': 'Open workbench',
      'home.projects': 'Projects',
      'home.guide': 'User guide',
      'home.hero.eyebrow': 'Research pipeline',
      'home.hero.title': 'Workbench',
      'home.hero.sub': 'Describe your idea clearly; the system breaks it into a plan, writes the code, deploys and runs it, then summarizes the result.',
      'home.hero.create': '+ New experiment',
      'home.stat.experiments': 'Experiments',
      'home.stat.running': 'Running',
      'home.stat.done': 'Done',
      'home.stat.servers': 'Servers',
      'home.llm.ok': 'LLM configured',
      'home.llm.missing': 'LLM not configured',
      'home.card.noRun': 'No runs yet',
      'home.landing.eyebrow': 'Research Experiment Assistant',
      'home.landing.title1': 'Hand over your idea,',
      'home.landing.title2': 'we watch the experiment for you.',
      'common.total': 'Total',
      'common.seconds': 's',
      'home.alert.failed': 'Recent failed runs:',
      'home.alert.suffix': 'did not finish',
      'home.timeline.recent': 'Recent',
      'common.runs': 'runs',
      'common.items': 'items',
      'common.loading': 'Loading…',
      'common.records': 'items',
      'projects.total': 'projects',
      'projects.cards': 'cards',
      'project.created': 'Created',
      'settings.pending': 'Pending setup',
      'settings.polling': 'Polling',
      'settings.stall': 'Stall alert',
      'settings.repos': 'repository configurations',
      'settings.reposHint': 'for pushing experiment code snapshots',
      'profile.complete': 'Profile complete',
      'common.hosts': 'servers',
      'common.repos': 'repos',
      'common.accounts': 'accounts',
      'common.platformAccounts': 'platform accounts',
      'common.accountManageHint': 'add / remove accounts and roles',
      'common.enabled': 'Enabled',
      'common.defaultOff': 'Off by default',
      'common.skills': 'skills',
      'common.proposals': 'proposals',
      'common.pendingReview': 'pending review',
      'common.researcher': 'Researcher',
      'common.noAffiliation': 'No affiliation / lab filled in',
      'settings.configured': 'Configured',
      'settings.notConfigured': 'Not configured',
      'settings.connected': 'Connected',
      'settings.ruleMode': 'Rule mode',
      'settings.llmConnected': 'LLM connected',
      'settings.ruleModeLong': 'Rule mode (no LLM connected)',
      'settings.temperature': 'Temperature',
      'settings.enabled': 'Enabled',
      'settings.disabled': 'Disabled',
      'settings.pushHint': 'push on success / failure / criterion miss',
      'settings.notRun': 'Not run',
      'exp.successLabel': 'Success:',
      'exp.failureLabel': 'Failure:',
      'project.experiments': 'Project experiments',
      'home.batchCompare': 'Batch experiment comparison',
      'home.personalProject': 'Personal project',
      'settings.kaka': 'Kaka',
      'settings.monitor': 'Monitor',
      'settings.pollingInterval': 'Polling interval',
      'settings.repoConfigs': 'Repository configs',
      'settings.notify': 'Notifications',
      'settings.aiEval': 'AI evaluation',
      'settings.regressionPassRate': 'Regression pass rate',
      'settings.aiSandbox': 'AI sandbox',
      'settings.toolAuditRecords': 'Tool call logs',
      'settings.accounts': 'Accounts',
      'settings.closed': 'Disabled',
      'settings.preferTopVenues': 'Prefer CCF-A / CAS Q1',
      'settings.byRelevance': 'By relevance',
      'settings.unlimited': 'Any',
      'nav.projects': 'Projects',
      'nav.experiments': 'Experiments',
      'nav.calendar': 'Calendar',
      'calendar.title': 'Experiment calendar',
      'calendar.monthPlan': 'Planned',
      'calendar.monthDone': 'Done',
      'calendar.rate': 'Completion',
      'calendar.hours': 'Est. hours',
      'calendar.today': 'Today',
      'calendar.new': '+ New plan',
      'calendar.hint': 'Click a blank day to plan, click a chip to edit; changing the date reschedules it.',
      'calendar.w1': 'Mon',
      'calendar.w2': 'Tue',
      'calendar.w3': 'Wed',
      'calendar.w4': 'Thu',
      'calendar.w5': 'Fri',
      'calendar.w6': 'Sat',
      'calendar.w7': 'Sun',
      'calendar.newTitle': 'New plan',
      'calendar.editTitle': 'Edit plan',
      'calendar.reset': 'Clear',
      'calendar.f.title': 'Title',
      'calendar.f.date': 'Date',
      'calendar.f.project': 'Project',
      'calendar.f.exp': 'Experiment',
      'calendar.f.hours': 'Est. hours',
      'calendar.f.status': 'Status',
      'calendar.f.note': 'Note (result / why skipped)',
      'calendar.f.none': 'None',
      'calendar.st.planned': 'Planned',
      'calendar.st.doing': 'Doing',
      'calendar.st.done': 'Done',
      'calendar.st.skipped': 'Skipped',
      'calendar.save': 'Save',
      'calendar.delete': 'Delete',
      'calendar.statsTitle': 'This month',
      'calendar.overdueTitle': 'Overdue',
      'calendar.none': 'Nothing overdue — nice.',
      'calendar.errTitle': 'Please enter a title',
      'calendar.errDate': 'Please pick a date',
      'calendar.saved': 'Saved',
      'calendar.confirmDelete': 'Delete this plan?',
      'calendar.deleted': 'Deleted',
      'nav.hosts': 'Servers',
      'nav.friends': 'Friends',
      'pod.title': 'Friends · Assistants',
      'pod.titleFull': 'Friends · SuperAgent · Kaka',
      'pod.collapse': 'Collapse',
      'pod.expand': 'Expand friends and assistants',
      'wx.title': 'Friends',
      'wx.sub': 'Chat · Share',
      'wx.ext': 'New window',
      'wx.close': 'Close',
      'nav.knowledge': 'Knowledge',
      'nav.terminal': 'Terminal',
      'nav.profile': 'Profile',
      'nav.settings': 'Settings',
      'nav.logout': 'Log out',
      'nav.admin': 'Operations',
      'nav.intro': 'About',
      'nav.list': 'List',
      'account.menu': 'Account',
      'account.security': 'Security',
      'account.trash': 'Trash',
      'kn.title': 'Knowledge base',
      'kn.sub': 'Search conclusions and failure lessons across projects; only projects you can access are shown.',
      'kn.conclusions': 'Search conclusions',
      'kn.conclusionsHint': 'All projects · filter by tag or metric',
      'kn.qPh': 'Keyword: augmentation, learning rate, OOM…',
      'kn.tagPh': 'Tag',
      'kn.metricPh': 'Metric',
      'kn.search': 'Search',
      'kn.emptyHint': 'Type a keyword and press Enter; leave empty to list recent conclusions.',
      'kn.failures': 'Failure knowledge',
      'kn.failuresHint': 'Grouped by error type · did similar failures get fixed later?',
      'kn.loading': 'Loading…',
      'kn.searching': 'Searching…',
      'kn.noResults': 'No matching conclusion. Try another keyword, or add a few conclusion cards in a project first.',
      'kn.searchFailed': 'Search failed',
      'kn.noFailures': 'No diagnosed failures yet. Failures are auto-diagnosed and grouped here.',
      'kn.loadFailed': 'Failed to load',
      'kn.stale': 'Evidence missing',
      'kn.staleTitle': 'Referenced runs no longer exist',
      'kn.basis': 'Based on',
      'kn.recent': 'Recent cases',
      'kn.willFix': 'Likely to fix next time',
      'kn.fixed': 'fixed',
      'brand.name': 'Research Assistant',
      'footer.local': 'Runs locally · binds 127.0.0.1 only · data in data/',
      'a11y.skip': 'Skip to main content',
      'a11y.langSwitch': 'Switch language — EN (beta): English coverage is still being completed on the main pages',
      'admin.enOnly': 'Some Operations dashboard labels are still in Chinese (EN beta; being completed).',
      'status.draft': 'Draft',
      'status.planned': 'Planned',
      'status.coded': 'Coded',
      'status.running': 'Running',
      'status.uploading': 'Uploading',
      'status.setup': 'Setting up',
      'status.pending': 'Pending',
      'status.done': 'Done',
      'status.finished': 'Finished',
      'status.failed': 'Failed',
      'status.lost': 'Lost',
      'status.stopped': 'Stopped',
      'status.unknown': 'Unknown',
      'common.retry': 'Retry',
      'common.close': 'Close',
      'common.save': 'Save',
      'common.cancel': 'Cancel',
      'auth.login': 'Log in',
      'auth.register': 'Register & enter',
      'auth.registerLink': 'No account yet? Register →',
      'auth.hasAccount': 'Already have an account?',
      'auth.backToLogin': 'Back to login',
      'report.title': 'Experiment Report',
      'report.back': '← Back to experiment',
      'report.print': 'Print / Save as PDF',
      'report.tex': 'LaTeX',
      'report.pdf': 'PDF (needs pandoc)',
      'report.style': 'Journal style',
      'terminal.readonly': 'Read-only',
      'terminal.modeShell': 'Shell',
      'terminal.modeShellTitle': 'Command line mode',
      'terminal.modeFiles': 'Files',
      'terminal.modeFilesTitle': 'File mode: explorer on the left, Kaka on the right',
      'terminal.fmExplorer': 'Explorer',
      'terminal.fmUp': 'Parent directory',
      'terminal.fmRefresh': 'Refresh directory',
      'terminal.fmCopy': 'Copy file path',
      'terminal.fmAsk': 'Ask Kaka about this file',
      'terminal.fmReload': 'Reload file',
      'terminal.fmNoFile': 'No file selected',
      'terminal.fmHint': 'Pick a file on the left to view it',
      'terminal.fmLoading': 'Loading…',
      'terminal.fmLoadFail': 'Failed to read',
      'terminal.fmEmptyDir': 'Empty directory',
      'terminal.fmEmptyFile': '(empty file)',
      'terminal.fmLines': 'lines',
      'terminal.fmTruncated': 'showing first 200 lines',
      'terminal.fmShowHidden': 'Show hidden items',
      'terminal.fmHideHidden': 'Hide dotfiles',
      'terminal.fmSearchPh': 'Search by name or path…',
      'terminal.fmSearchAria': 'Search files',
      'terminal.fmSearchClear': 'Clear search',
      'terminal.fmSearchHint': 'Automatically skips .git, node_modules, virtualenvs and other large folders',
      'terminal.fmSearching': 'Searching…',
      'terminal.fmSearchFail': 'Search failed',
      'terminal.fmSearchEmpty': 'No matching files',
      'terminal.fmSearchEmptyShort': 'No matches',
      'terminal.fmSearchIncomplete': 'No matches; the search stopped early',
      'terminal.fmSearchCount': '{n} results',
      'terminal.fmSearchShown': 'showing first {n}',
      'terminal.fmSearchPartial': 'large dependency / cache folders were skipped; results may be incomplete',
      'terminal.fmHiddenCount': '{n} hidden items · click to show',
      'terminal.fmToggleView': 'Toggle preview / source',
      'terminal.fmViewSource': 'Source',
      'terminal.fmViewPreview': 'Preview',
      'terminal.fmWrap': 'Wrap lines',
      'terminal.fmLoadMore': 'Load more',
      'terminal.fmRetry': 'Retry',
      'terminal.fmReadOnlyHint': 'Read-only preview · copyable',
      'terminal.fmCopyContent': 'Copy content',
      'terminal.fmContentCopied': 'Content copied',
      'terminal.fmCopyFail': 'Copy failed; select the text manually',
      'terminal.fmPlainText': 'Plain text',
      'terminal.fmKindImage': 'Image',
      'terminal.fmKindBinary': 'Binary',
      'terminal.fmImageFail': 'Image could not be displayed; the file may not be a valid image',
      'terminal.fmZoom': 'Image zoom',
      'terminal.fmZoomFit': 'Fit width',
      'terminal.fmZoomFitShort': 'Fit',
      'terminal.fmZoomIn': 'Zoom in',
      'terminal.fmZoomOut': 'Zoom out',
      'terminal.fmBinaryTitle': 'Preview is not available for this file type',
      'terminal.fmBinaryHint': 'This is a binary or unsupported file format. Download it and open it with a local app.',
      'terminal.fmTableCut': 'showing first 1000 rows / 100 columns',
      'terminal.fmJsonFormatted': 'formatted',
      'terminal.fmJsonInvalid': 'invalid JSON; shown as source',
      'terminal.fmCopied': 'Path copied',
      'terminal.fmUpload': 'Upload files to current directory',
      'terminal.fmDropHint': 'Release to upload into current directory',
      'terminal.fmDownload': 'Download',
      'terminal.fmCd': 'Open containing directory in terminal',
      'terminal.fmReadOnly': 'Read-only session cannot upload',
      'terminal.fmPickFirst': 'Pick a file on the left first',
      'terminal.fmPreviewFail': 'This file cannot be previewed, so Kaka gets no content either',
      'terminal.fmRwOff': 'File editing is off: download, upload and open-in-terminal only',
      'terminal.fmRwOn': 'File editing is on: delete and edit files',
      'terminal.fmRwOnToast': 'On: you can delete and edit files',
      'terminal.fmRwOffToast': 'Off: download, upload and open-in-terminal only',
      'terminal.fmRwNeedOn': 'Turn file editing on first (the lock on the left)',
      'terminal.fmRwReadOnly': 'Read-only session cannot enable file editing',
      'terminal.fmDelete': 'Delete',
      'terminal.fmDeleteDir': 'Delete folder (with all contents)',
      'terminal.fmDeleteConfirm': 'Delete ',
      'terminal.fmDelDirConfirm': 'Delete folder ',
      'terminal.fmDelDirConfirm2': 'Confirm again: ',
      'terminal.fmDeleteFail': 'Delete failed',
      'terminal.fmDeleted': 'Deleted',
      'terminal.fmEdit': 'Edit this file',
      'terminal.fmEditHint': 'Saving overwrites the remote file',
      'terminal.fmCancel': 'Cancel',
      'terminal.fmSave': 'Save',
      'terminal.fmSaved': 'Saved',
      'terminal.fmSaveFail': 'Save failed',
      'terminal.fmKaka': 'Kaka · File assistant',
      'terminal.fmKakaClear': 'Clear chat',
      'terminal.fmKakaRefresh': 'Refresh tasks',
      'terminal.fmKakaHint': 'Ask Kaka a question, or tell it what to do on this machine. Server operations are split into steps; each command runs only after you approve.',
      'terminal.fmKakaPh': 'Ask Kaka a question, or tell it to do something on this machine…',
      'terminal.fmKakaInputAria': 'Ask Kaka or give it a task',
      'terminal.fmKakaRo': 'Read-only mode: you can ask Kaka questions, but tasks cannot be dispatched.',
      'terminal.fmKakaSend': 'Send',
      'terminal.fmTagTask': 'Task',
      'terminal.fmTaskFold': 'Hide steps',
      'terminal.fmTaskUnfold': 'Show steps',
      'terminal.fmThinking': 'Kaka is reading…',
      'terminal.fmRule': 'rules',
      'terminal.fmFail': 'Request failed',
      'terminal.fmAskSummary': 'Summarize file',
      'terminal.fmAskError': 'How to fix the error',
      'terminal.fmAskRisk': 'Any risks',
      'terminal.fmAskPrompt': 'Please analyze this file: what does it do, and is anything obviously wrong?',
      'terminal.fmQSummary': 'Summarize what this file does and list any obvious problems',
      'terminal.fmQError': 'How do I fix the errors or exceptions in this file? Give concrete changes',
      'terminal.fmQRisk': 'What risks should I watch for before running this code?',
      'terminal.sideToggle': 'Sidebar',
      'terminal.reconnect': 'Reconnect',
      'terminal.switchHost': 'Switch server',
      'terminal.retry': 'Reconnect',
      'terminal.sideTabs': 'Sidebar',
      'terminal.tabStats': 'Stats',
      'terminal.paneStats': 'Resources',
      'terminal.paneFiles': 'Files',
      'terminal.paneUpload': 'Upload files',
      'terminal.paneProcs': 'Running processes',
      'terminal.paneCmds': 'Command snippets',
      'terminal.refresh': 'Refresh',
      'terminal.cpu': 'CPU',
      'terminal.memory': 'Memory',
      'terminal.disk': 'Disk',
      'terminal.cores': 'cores',
      'terminal.load': 'Load',
      'terminal.free': 'free',
      'terminal.util': 'Util',
      'terminal.vram': 'VRAM',
      'terminal.noGpu': 'No GPU detected',
      'terminal.updated': 'Updated',
      'terminal.statFail': 'Collection failed',
      'terminal.uploadHint': 'Click to select files, or drop them here',
      'terminal.uploadSub': 'Upload to the host home directory (~)',
      'terminal.uploadPath': 'Subdirectory (optional, relative to home ~)',
      'terminal.uploadPathPh': 'e.g. datasets',
      'terminal.uploadBtn': 'Upload',
      'terminal.uploading': 'Uploading…',
      'terminal.uploadFail': 'Upload failed',
      'terminal.signing': 'Connecting…',
      'terminal.ticketFail': 'Ticket failed',
      'terminal.ticketErr': 'Could not get a terminal ticket',
      'terminal.connected': 'Connected',
      'terminal.connRo': 'Connected (read-only)',
      'terminal.roNotice': 'Read-only mode: input disabled',
      'terminal.connFail': 'Connection failed',
      'terminal.ended': 'Session ended',
      'terminal.endedHint': 'The remote session has ended. Click Reconnect to start a new one.',
      'terminal.disconnected': 'Disconnected',
      'terminal.reconnecting': 'Reconnecting…',
      'terminal.disconnectHint': 'Connection lost. The network dropped or the server closed the session.',
      'terminal.sideToggleTitle': 'Toggle sidebar',
      'terminal.sideClose': 'Close sidebar',
      'terminal.fontMinus': 'Decrease font size',
      'terminal.fontPlus': 'Increase font size',
      'terminal.tabProcs': 'Procs',
      'terminal.tabCmds': 'Cmds',
      'terminal.loading': 'Loading…',
      'terminal.fileFail': 'Load failed',
      'terminal.fileEmpty': 'Directory is empty',
      'terminal.newName': 'New name',
      'terminal.operationFail': 'Operation failed',
      'terminal.deleteTitle': 'Delete file',
      'terminal.deleteDirHint': 'The directory and all its contents will be deleted: ',
      'terminal.deleteHint': 'Delete this file: ',
      'terminal.deleteConfirm': 'Delete',
      'terminal.deleted': 'Deleted',
      'terminal.noProcs': 'No matching processes',
      'terminal.kill': 'Kill',
      'terminal.killConfirm': 'Enter the PID to confirm termination',
      'terminal.killPidHint': 'Target PID: ',
      'terminal.pidMismatch': 'PID mismatch, cancelled',
      'terminal.killed': 'Terminated',
      'terminal.builtinCmds': 'Common commands',
      'terminal.customCmds': 'Custom commands',
      'terminal.cmdNamePh': 'Name',
      'terminal.cmdValuePh': 'Command',
      'terminal.cmdAdd': 'Add',
      'terminal.noCustomCmd': 'No custom commands yet',
      'terminal.cmdWorkdir': 'Go to workdir',
      'terminal.cmdGpuWatch': 'GPU usage',
      'terminal.cmdDiskUsage': 'Disk usage',
      'terminal.cmdPyEnv': 'Python environment',
      'terminal.tabExp': 'Exp',
      'terminal.tabEnv': 'Env',
      'terminal.tabFwd': 'Ports',
      'terminal.tabSess': 'Recs',
      'terminal.paneExp': 'Experiments & logs',
      'terminal.paneEnv': 'Environment snapshots',
      'terminal.paneFwd': 'Port forwarding',
      'terminal.paneSess': 'Session recordings',
      'terminal.tabAgent': 'Agent',
      'terminal.paneAgent': 'Agent runs',
      'terminal.agentPh': 'e.g. check free space on /data and clean logs older than 30 days',
      'terminal.agentHint': 'The agent only drafts and prepares commands — each one runs only after you approve; "Reject" makes it re-plan.',
      'terminal.agentRoNotice': 'Read-only session: tasks cannot be dispatched.',
      'terminal.agentStart': 'Run agent',
      'terminal.agentCancel': 'Cancel task',
      'terminal.agentFiles': 'Files',
      'terminal.agentModalTitle': 'This step changes the server',
      'terminal.agentModalHint': 'Local scan found nothing obvious; still verify the path and consequences.',
      'terminal.agentModalNote': 'Reason (optional)',
      'terminal.agentModalNotePh': 'e.g. keep these logs for comparison',
      'terminal.agentSkip': 'Skip',
      'terminal.agentReject': 'Reject',
      'terminal.agentApprove': 'Run',
      'terminal.agentSt_planning': 'Planning',
      'terminal.agentSt_running': 'Running',
      'terminal.agentSt_awaiting': 'Awaiting you',
      'terminal.agentSt_pending': 'Pending',
      'terminal.agentSt_approved': 'Approved',
      'terminal.agentSt_rejected': 'Rejected',
      'terminal.agentSt_skipped': 'Skipped',
      'terminal.agentSt_done': 'Done',
      'terminal.agentSt_failed': 'Failed',
      'terminal.agentSt_cancelled': 'Cancelled',
      'terminal.agentHigh': 'High risk',
      'terminal.agentMedium': 'Medium',
      'terminal.agentDecide': 'Review step',
      'terminal.agentReady': 'Ready',
      'terminal.agentNoLLM': 'No LLM configured, cannot plan',
      'terminal.agentLoadFail': 'Load failed',
      'terminal.agentEmpty': 'No tasks yet. Describe a goal to start.',
      'terminal.agentStarted': 'Task created, planning steps',
      'terminal.agentCancelled': 'Task cancelled',
      'terminal.agentApproved': 'Approved, running now',
      'terminal.agentRejected': 'Rejected, agent is replanning',
      'terminal.agentSkipped': 'Skipped, moving on',
      'terminal.agentGoalShort': 'Goal is too short, need at least 4 characters',
      'terminal.agentPlanningHint': 'Breaking the goal into steps…',
      'terminal.agentAskFile': 'Explain what this file does: ',
      'terminal.agentAskDir': 'Show me what is in this directory: ',
      'terminal.agentUseFile': 'Use current file',
      'terminal.agentUseFileTitle': 'Put the current directory or selected file into the goal box',
      'terminal.agentFilesEmpty': 'Empty directory',
      'terminal.agentRiskHigh': 'High-risk command: type yes below to run it.',
      'terminal.agentRiskWhy': 'Local scan says: ',
      'terminal.agentRiskNone': 'Local scan found nothing obvious; still verify the path and consequences.',
      'terminal.newSession': 'New session',
      'terminal.newSessionTitle': 'New session',
      'terminal.newSessionRo': 'RO',
      'terminal.newSessionRoTitle': 'New read-only observer session',
      'terminal.session': 'Session',
      'terminal.roSession': 'Read-only session',
      'terminal.renameSession': 'Rename session',
      'terminal.sessionName': 'Session name',
      'terminal.tooManySessions': 'At most 6 sessions at once',
      'terminal.search': 'Search',
      'terminal.searchTitle': 'Search this session buffer',
      'terminal.searchPh': 'Search in this session…',
      'terminal.record': 'Record',
      'terminal.recordTitle': 'Record this session for later',
      'terminal.recording': 'Recording',
      'terminal.export': 'Export',
      'terminal.exportTitle': 'Export this session buffer to a local file',
      'terminal.exportEmpty': 'This session has no output yet',
      'terminal.notConnected': 'Not connected yet, wait for the session',
      'terminal.recStopped': 'Recording stopped',
      'terminal.emptyDir': 'Empty directory',
      'terminal.emptyFile': '(empty file)',
      'terminal.uploaded': 'uploaded',
      'terminal.askTitle': 'Ask Kaka',
      'terminal.askPh': 'e.g. which GPU is free / find the largest files here',
      'terminal.askBtn': 'Generate command',
      'terminal.askClear': 'Clear',
      'terminal.askBusy': 'Kaka is thinking…',
      'terminal.askNeedQ': 'Tell me what you want to do first',
      'terminal.askNoCmd': 'This question cannot be turned into a command',
      'terminal.askInsert': 'Insert into terminal',
      'terminal.askMultiline': 'Merged into one line — press Enter yourself to run',
      'terminal.askHighTitle': 'High-risk command — insert anyway?',
      'terminal.askHighMsg': 'It only goes into the terminal input line; nothing runs until you press Enter.',
      'terminal.askHighMsg2': 'Check the path and flags character by character — deletes and overwrites especially',
      'terminal.askHighOk': 'Insert',
      'terminal.askCancel': 'Cancel',
      'terminal.askCopy': 'Copy',
      'terminal.askAlts': 'Alternatives',
      'terminal.copied': 'Copied',
      'terminal.copyFail': 'Copy failed',
      'terminal.cmdEmpty': 'Enter a command first',
      'terminal.showCmd': 'cmd',
      'terminal.killTitle': 'Kill remote process',
      'terminal.killWarn1': 'The process gets kill -TERM; unsaved progress may be lost',
      'terminal.killWarn2': 'If it is writing run.log, the log ends here',
      'terminal.killFail': 'Kill failed',
      'terminal.procFail': 'Process scan failed',
      'terminal.noProc': 'No manually started Python script found',
      'terminal.showProcs': 'GPU processes',
      'terminal.hideProcs': 'Hide processes',
      'terminal.gpuFree': 'Idle: no compute process',
      'terminal.gpuFail': 'Failed to collect GPU processes',
      'terminal.noExp': 'No experiment runs on this host yet',
      'terminal.runsUnit': 'runs',
      'terminal.openExp': 'Open experiment',
      'terminal.allExps': 'All experiments ↗',
      'terminal.noRun': 'No runs',
      'terminal.viewLog': 'log',
      'terminal.runLog': 'Run',
      'terminal.runRunning': 'Running',
      'terminal.runOk': 'Success',
      'terminal.runFail': 'Failed',
      'terminal.runKilled': 'Killed',
      'terminal.runCancel': 'Cancelled',
      'terminal.runPending': 'Pending',
      'terminal.runUploading': 'Uploading',
      'terminal.runSetup': 'Setting up',
      'terminal.runFinished': 'Finished',
      'terminal.runLost': 'Lost',
      'terminal.logKwPh': 'Highlight keyword',
      'terminal.logPause': 'Pause',
      'terminal.logResume': 'Resume',
      'terminal.logPaused': 'Paused',
      'terminal.logMissing': 'run.log not found yet',
      'terminal.logEmpty': '(no output yet)',
      'terminal.envLabelPh': 'Snapshot label (optional)',
      'terminal.envSnap': 'Capture environment',
      'terminal.envSnapping': 'Capturing…',
      'terminal.envSnapOk': 'Environment captured',
      'terminal.envDiff': 'Diff',
      'terminal.envPick': 'Select for comparison',
      'terminal.envPicked': 'Selected',
      'terminal.envMax2': 'Compare at most two snapshots',
      'terminal.noEnvSnap': 'No snapshots yet, capture one above',
      'terminal.detail': 'Details',
      'terminal.raw': 'Raw',
      'terminal.del': 'Delete',
      'terminal.pkgs': 'packages',
      'terminal.moreLines': 'Only the first 60 lines, export for the full list',
      // T31：后端稳定错误码 → 英文文案（app.js 的 api() 会优先用这些）
      'err.E_SERVER_ERROR': 'Server error, please retry later',
      'err.E_UNAUTHENTICATED': 'Please sign in first',
      'err.E_SESSION_EXPIRED': 'Session expired, please sign in again',
      'err.E_CSRF_EXPIRED': 'Page expired, please refresh and retry',
      'err.E_ORIGIN_REJECTED': 'Cross-site request rejected',
      'err.E_NOT_FOUND': 'Not found or no permission',
      'err.E_BAD_CREDENTIALS': 'Wrong username or password',
      'err.E_REGISTER_CLOSED': 'Registration is closed, ask an admin for an account',
      'err.E_USER_NOT_FOUND': 'No such user',
      'err.E_PROJECT_ROLE_DENIED': 'Your project role cannot do this',
      'err.E_PROJECT_NAME_INVALID': 'Project name must be 1-80 characters',
      'err.E_ROLE_INVALID': 'Role must be owner / editor / viewer',
      'err.E_EXPERIMENT_NOT_FOUND': 'Experiment not found',
      'err.E_RUN_NOT_FOUND': 'Run not found',
      'err.E_HOST_NOT_FOUND': 'Host not found',
      'err.E_HOST_REQUIRED': 'Please choose a host to run on',
      'err.E_SNAPSHOT_NOT_FOUND': 'Snapshot not found',
      'err.E_RECORDING_NOT_FOUND': 'Recording not found',
      'err.E_MESSAGE_NOT_FOUND': 'Message not found or no permission',
      'err.E_NO_UPDATABLE_FIELDS': 'No updatable fields',
      'err.E_PORT_INVALID': 'Port must be a number',
      'err.E_TIME_FORMAT_INVALID': 'Invalid time format',
      'err.E_MEMBER_ROLE_UPDATE_FAILED': 'Cannot update this member role',
      'err.E_MEMBER_REMOVE_FAILED': 'Owner cannot be removed, or member not found',
      'err.E_PERSONAL_WORKSPACE_READONLY': 'The personal workspace cannot be deleted',
      'err.E_PROJECT_DELETE_FAILED': 'Cannot delete the project',
      'err.E_PROJECT_ARCHIVE_FAILED': 'Cannot archive the project',
      'err.E_EXPERIMENT_MOVE_FAILED': 'Cannot move the experiment to that project',
      'err.E_INNOVATION_TOO_SHORT': 'Innovation note is too short (10+ characters)',
      'err.E_NO_PARAM_COMBINATION': 'No parameter combination to create',
      'err.E_COMPARE_IDS_REQUIRED': 'Pick experiments to compare first',
      'err.E_METRIC_REQUIRED': 'Please name a metric',
      'err.E_IDS_NOT_ARRAY': 'ids must be an array',
      'err.E_NO_CODE_SNAPSHOT': 'This run did not capture a git snapshot',
      'err.E_CONFIG_NOT_FOUND': 'Config not found',
      'err.E_QUOTA_NOT_NUMBER': 'Monthly quota must be a number',
      'err.E_QUOTA_NEGATIVE': 'Monthly quota cannot be negative',
      'err.E_IS_A_DIRECTORY': 'This is a directory',
      'err.E_MODE_INVALID': 'Mode must be autonomous or copilot',
      'terminal.envDelTitle': 'Delete environment snapshot',
      'terminal.envDelWarn': 'The stored dependency list is removed; the remote env is untouched',
      'terminal.diffAdded': 'added',
      'terminal.diffRemoved': 'removed',
      'terminal.diffChanged': 'changed',
      'terminal.diffSame': 'No dependency difference',
      'terminal.fwdRemote': 'Remote port',
      'terminal.fwdLocal': 'Local port (blank = auto)',
      'terminal.fwdAdd': 'Start forwarding',
      'terminal.fwdTip': 'Listens on 127.0.0.1 only: open remote TensorBoard / Jupyter in your local browser.',
      'terminal.fwdConns': 'conns',
      'terminal.fwdKnownTitle': 'Common ports (click to fill)',
      'terminal.fwdKnownAs': 'Detected',
      'terminal.fwdProbe': 'Detect path',
      'terminal.fwdProbeOk': 'Service path detected',
      'terminal.fwdProbeFailed': 'No path detected — is the service running on the remote?',
      'terminal.fwdStop': 'Stop',
      'terminal.fwdStopped': 'Forwarding stopped',
      'terminal.fwdOk': 'Forwarding started',
      'terminal.fwdPortErr': 'Remote port must be 1-65535',
      'terminal.noFwd': 'No forwarding rules yet',
      'terminal.recSearchPh': 'Search recordings (keyword)',
      'terminal.recSearch': 'Search',
      'terminal.noRec': 'No recordings yet, hit Record above',
      'terminal.recNoHit': 'No matching recording content',
      'terminal.recHits': 'hits',
      'terminal.recEmpty': '(recording is empty)',
      'terminal.recMoreHits': 'Too many hits, showing the first 200',
      'terminal.recDelTitle': 'Delete recording',
      'terminal.recDelWarn': 'The recording file and index are removed permanently',
      'terminal.view': 'View',
      'terminal.download': 'Download'
    }
  };

  var KEY = 'rekit-lang';
  var lang = 'zh-CN';
  try { lang = localStorage.getItem(KEY) || 'zh-CN'; } catch (e) { /* 隐私模式 */ }
  if (!DICT[lang]) lang = 'zh-CN';

  function t(key, fallback) {
    var d = DICT[lang] || DICT['zh-CN'];
    return d[key] !== undefined ? d[key] : (fallback !== undefined ? fallback : key);
  }

  // T30：zh -> en 整句映射（i18n.map.js）按需加载——中文界面用不到，省下约 64KB。
  // 映射文件地址由模板的 <meta name="i18n-map"> 提供（带内容指纹）。
  function mapUrl() {
    var m = document.querySelector('meta[name="i18n-map"]');
    return m ? m.getAttribute('content') : '';
  }

  var mapWaiters = [];
  var mapLoading = false;

  function flushMap() {
    var list = mapWaiters;
    mapWaiters = [];
    for (var i = 0; i < list.length; i++) {
      try { list[i](); } catch (e) { /* 单个回调失败不影响其它 */ }
    }
  }

  function loadMap(cb) {
    if (global.I18N_MAP) { if (cb) cb(); return; }
    var url = mapUrl();
    if (!url) { if (cb) cb(); return; }
    if (cb) mapWaiters.push(cb);
    if (mapLoading) return;
    mapLoading = true;
    var s = document.createElement('script');
    s.src = url;
    s.async = true;
    s.onload = s.onerror = function () { mapLoading = false; flushMap(); };
    document.head.appendChild(s);
  }

  var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEXTAREA: 0, CODE: 0 };

  // 时长里的中文单位换成英文缩写：23小时44分 → 23h 44m
  function durEn(s) {
    return String(s)
      .replace(/(\d+)\s*天/g, '$1d')
      .replace(/(\d+)\s*(?:小时|时)/g, '$1h')
      .replace(/(\d+)\s*(?:分钟|分)/g, '$1m')
      .replace(/(\d+)\s*秒/g, '$1s')
      .replace(/\s+/g, ' ')
      .trim();
  }

  // T31：带变量的动态串（"已运行 23小时44分"）整句映射覆盖不了，
  // 用模式兜底。只匹配中文固定词开头 + 明确结构，匹配不上就原样返回，
  // 不会误伤用户数据（项目名、实验标题）。
  var PATTERNS = [
    [/^已运行\s*(.+)$/, function (m) { return 'Running for ' + durEn(m[1]); }],
    [/^CPU\s*(\S+)\s*·\s*内存\s*(.+)$/, function (m) { return 'CPU ' + m[1] + ' · Mem ' + m[2]; }],
    [/^PID\s*(\d+)\s*·\s*父进程\s*(\d+)$/, function (m) { return 'PID ' + m[1] + ' · Parent ' + m[2]; }],
    [/^待办（(\d+)）$/, function (m) { return 'Todos (' + m[1] + ')'; }],
    [/^(\d+)\s*个项目$/, function (m) { return m[1] + ' project(s)'; }],
    [/^本月用量（(.+)）$/, function (m) { return 'This month (' + m[1] + ')'; }],
    [/^共\s*(\d+)\s*条提案（含历史）$/, function (m) { return m[1] + ' proposal(s) total (incl. history)'; }],
    [/^·\s*生效\s*(\d+)$/, function (m) { return '· ' + m[1] + ' active'; }],
    [/^—\s*·\s*状态\s*(\S+)\s*·\s*生成于\s*(.+)$/, function (m) { return '— · Status ' + m[1] + ' · Generated ' + m[2]; }],
    [/^实测数据点\s*(\d+)\s*条；$/, function (m) { return 'Observed data points: ' + m[1] + ';'; }],
    [/^LLM 调用\s*(\d+)\s*次，总 token\s*([\d,]+)，成本\s*(.+)。$/, function (m) {
      return 'LLM calls ' + m[1] + ', total token ' + m[2] + ', cost ' + m[3] + '.';
    }],
    [/^随机种子（seed）：(.+)$/, function (m) { return 'Random seed: ' + m[1]; }],
    [/^服务器：(.+)$/, function (m) { return 'Server: ' + m[1]; }],
    [/^代码快照 commit：(.+)$/, function (m) { return 'Code snapshot commit: ' + m[1]; }],
    [/^采集时间：(.+)$/, function (m) { return 'Captured at: ' + m[1]; }],
    [/^最近\s*(\d+)\s*次行为中\s*(\d+)\s*次被标记有用.*$/, function (m) {
      return 'Of the last ' + m[1] + ' actions, ' + m[2] + ' were marked useful; keep the current phrasing and evidence structure.';
    }],
    [/^已读取\s*(.+)$/, function (m) { return 'Loaded ' + m[1]; }],
    [/^已导入：(.+)$/, function (m) { return 'Imported: ' + m[1]; }],
    [/^邀请链接已复制：(.+)$/, function (m) { return 'Invite link copied: ' + m[1]; }],
    [/^邀请链接：(.+)$/, function (m) { return 'Invite link: ' + m[1]; }],
    [/^新意：(.+)$/, function (m) { return 'Novelty: ' + m[1]; }],
    [/^(\d+)\s*条记录$/, function (m) { return m[1] + ' record(s)'; }],
    [/^最近一次\s*(\d+)\/(\d+)\s*通过$/, function (m) { return 'Last run: ' + m[1] + '/' + m[2] + ' passed'; }],
    [/^(\d+)\s*项通过\s*·\s*(\d+)\s*项失败$/, function (m) { return m[1] + ' passed · ' + m[2] + ' failed'; }],
    [/^预约对账（(.+)）$/, function (m) { return 'Reservation reconciliation (' + tr(m[1]) + ')'; }],
    // val/acc（越高越好）验证集准确率 → val/acc (higher is better) Validation accuracy
    [/^(\S+)（(越高越好|越低越好)）(.+)$/, function (m) {
      return m[1] + ' (' + tr(m[2]) + ') ' + tr(m[3]);
    }],
    [/^未在指标中找到对应数值\s*(\d+)\s*条。$/, function (m) { return 'Numbers not found in metrics: ' + m[1] + '.'; }],
    [/^(.+?)\s*·\s*实验$/, function (m) { return m[1] + ' · Experiment'; }],
    [/^实现步骤\s*·\s*(.+)$/, function (m) { return 'Steps · ' + m[1]; }],
    [/^预计耗时：(.+)$/, function (m) {
      return 'Estimated time: ' + String(m[1]).replace(/^约\s*/, 'about ')
        .replace(/（/g, ' (').replace(/）/g, ')')
        .replace(/CPU 可跑/, 'runs on CPU')
        .replace(/(\d+)\s*分钟?/g, '$1 min')
        .replace(/(\d+)\s*小时/g, '$1 h');
    }],
    [/^(\d+)\s*个文件\s*·\s*入口\s*(.+)$/, function (m) { return m[1] + ' file(s) · entry ' + m[2]; }],
    [/^(\d+)\s*行\s*·\s*(.+)$/, function (m) { return m[1] + ' lines · ' + m[2]; }],
    [/^LLM 用量\s*调用次数(\d+)\s*总 Token\s*([\d,]+)\s*输入\s*\/\s*输出\s*([\d,]+)\/([\d,]+)\s*成本\s*(.*)$/, function (m) {
      return 'LLM usage: ' + m[1] + ' calls, ' + m[2] + ' total tokens, in/out ' + m[3] + '/' + m[4] + ', cost ' + m[5];
    }],
    [/^卡卡：当前阶段\s*·\s*(\S+)$/, function (m) { return 'Kaka: current stage · ' + tr(m[1]); }],
    // I7：首页 / 搜索 / 通知 / 运营看板等动态拼接串
    [/^(\d+)\s*分钟前$/, function (m) { return m[1] + ' min ago'; }],
    [/^(\d+)\s*小时前$/, function (m) { return m[1] + ' h ago'; }],
    [/^(\d+)\s*条未读$/, function (m) { return m[1] + ' unread'; }],
    [/^(\d+)\s*条结果$/, function (m) { return m[1] + ' result(s)'; }],
    [/^(.+?)还有\s*(\d+)\s*条\s*·\s*查看全部 →$/, function (m) {
      return tr(m[1]) + ': ' + m[2] + ' more · View all →';
    }],
    [/^(.+?)\s*的日历$/, function (m) { return m[1] + "'s calendar"; }],
    [/^没有找到「(.+)」相关内容，试试更短的关键词。$/, function (m) {
      return 'No results for “' + m[1] + '”. Try a shorter keyword.';
    }],
    [/^没有找到「(.+)」相关内容$/, function (m) { return 'No results for “' + m[1] + '”'; }],
    [/^实验 #(\d+)$/, function (m) { return 'Experiment #' + m[1]; }],
    [/^跟随 (.+)$/, function (m) { return 'Using ' + m[1]; }],
    [/^(\d+)\/4 已就绪$/, function (m) { return m[1] + '/4 ready'; }],
    [/^(\d+) 条开启$/, function (m) { return m[1] + ' enabled'; }],
    [/^\+(\d+) 条$/, function (m) { return '+' + m[1] + ' more'; }],
    [/^(\d+) 次调用$/, function (m) { return m[1] + ' call(s)'; }],
    [/^(\d+) 条邮件提醒$/, function (m) { return m[1] + ' email reminders'; }],
    [/^全部已读（(\d+)）$/, function (m) { return 'Mark all read (' + m[1] + ')'; }],
    [/^(.+) · 未读$/, function (m) { return m[1] + ' · Unread'; }],
    [/^(\d+)\s*条$/, function (m) { return m[1] + ' item(s)'; }],
    [/^第 (\d+) \/ (\d+) 页$/, function (m) { return 'Page ' + m[1] + ' of ' + m[2]; }],
    [/^加载更多（还有 (\d+) 条）$/, function (m) { return 'Load more (' + m[1] + ' left)'; }],
    [/^(.+?) 申请加入（(.+)）$/, function (m) { return m[1] + ' requests to join (' + m[2] + ')'; }],
    [/^run #(\d+) 待总结$/, function (m) { return 'run #' + m[1] + ' awaiting summary'; }],
    [/^run #(\d+) 失败待诊断$/, function (m) { return 'run #' + m[1] + ' failed, awaiting diagnosis'; }],
    [/^你是此项目的 (.+?)，只能查看和管理你有权限的内容。$/, function (m) {
      return 'You are ' + tr(m[1]) + ' on this project; you can only view and manage what you have access to.';
    }],
    [/^用户 (\d+)$/, function (m) { return 'User ' + m[1]; }],
    [/^引用 (\d+) 个 run$/, function (m) { return m[1] + ' run(s) cited'; }],
    [/^适用：(.+)$/, function (m) { return 'Applies to: ' + m[1]; }],
    [/^反例：(.+)$/, function (m) { return 'Counterexample: ' + m[1]; }],
    [/^有 (\d+) 个下游实验的依据已过期，建议复核。$/, function (m) {
      return m[1] + ' downstream experiment(s) have stale evidence; review recommended.';
    }],
    [/^全平台 (\d+) 个账号 · (\d+) 个项目 · (\d+) 个实验$/, function (m) {
      return m[1] + ' accounts · ' + m[2] + ' projects · ' + m[3] + ' experiments platform-wide';
    }],
    [/^只看(.+?) →$/, function (m) { return 'View only ' + tr(m[1]) + ' →'; }],
    [/^共 (\d+) 条$/, function (m) { return m[1] + ' result(s)'; }],
    [/^近 (\d+) 天$/, function (m) { return 'Last ' + m[1] + ' days'; }],
    [/^近 (\d+) 天内$/, function (m) { return 'within the last ' + m[1] + ' days'; }],
    [/^上次登录 (.+)$/, function (m) { return 'Last login ' + m[1]; }],
    [/^选择实验 (.+)$/, function (m) { return 'Select experiment ' + m[1]; }],
    [/^已等 (.+)$/, function (m) { return 'Waiting ' + m[1]; }],
    // 第21版 I7 补充：动态串（成本 / 队列 / 项目费用 / 运营看板数字）
    [/^生成于 (.+)$/, function (m) { return 'Generated at ' + m[1]; }],
    [/^run #(\d+) · 开始于 (.+)$/, function (m) { return 'run #' + m[1] + ' · started ' + m[2]; }],
    [/^成本 ≈ (.+) 元 · (.+) GPU·时$/, function (m) { return 'Cost ≈ CNY ' + m[1] + ' · ' + m[2] + ' GPU·h'; }],
    [/^并发上限 (\d+) · 当前运行 (\d+) · 单项目上限 (\d+)$/, function (m) {
      return 'Concurrency cap ' + m[1] + ' · running ' + m[2] + ' · per-project cap ' + m[3];
    }],
    [/^(.+) · (.+) · 第 (\d+) 位$/, function (m) { return m[1] + ' · ' + tr(m[2]) + ' · #' + m[3] + ' in queue'; }],
    [/^run #(\d+) 状态为 (\w+)，诊断指向：(.+)。卡卡建议先看失败诊断再决定重试。$/, function (m) {
      return 'run #' + m[1] + ' is ' + m[2] + '; diagnosis points to: ' + tr(m[3]) + '. Kaka suggests checking the failure diagnosis before retrying.';
    }],
    [/^失败诊断 · (.+)$/, function (m) { return 'Failure diagnosis · ' + tr(m[1]); }],
    [/^第 (\d+) 行：(.+)$/, function (m) { return 'Line ' + m[1] + ': ' + m[2]; }],
    [/^共 (\d+) 次运行；(\d+) 次因主机未设单价未计费$/, function (m) {
      return m[1] + ' runs total; ' + m[2] + ' unbilled (host has no price)';
    }],
    [/^按实验：(.+)$/, function (m) { return 'By experiment: ' + m[1]; }],
    [/^按人：(.+)$/, function (m) { return 'By person: ' + m[1]; }],
    [/^ETA 校准（(.+)）：还没有足够的预计 vs 实际记录$/, function (m) {
      return 'ETA calibration (' + m[1] + '): not enough estimated vs actual records yet';
    }],
    [/^(.+) · 密码登录$/, function (m) { return m[1] + ' · password login'; }],
    [/^(.+) · 密钥登录$/, function (m) { return m[1] + ' · key login'; }],
    [/^([\d.]+) 元\/卡·时$/, function (m) { return m[1] + ' CNY/card·h'; }],
    [/^扫描失败：(.+)$/, function (m) { return 'Scan failed: ' + tr(m[1]); }],
    [/^SSH 连接失败：(.+)$/, function (m) {
      return 'SSH connection failed: ' + m[1].replace(/（错误号 ([0-9a-f]+)）/, ' (error ID $1)');
    }],
    [/^实验：(.+)$/, function (m) { return 'Experiment: ' + m[1]; }],
    [/^run #(\d+) 完成$/, function (m) { return 'run #' + m[1] + ' finished'; }],
    [/^run #(\d+) 失败$/, function (m) { return 'run #' + m[1] + ' failed'; }],
    [/^实验《(.+)》$/, function (m) { return 'Experiment “' + m[1] + '”'; }],
    [/^运行结束：(.+)$/, function (m) { return 'Run finished: ' + m[1]; }],
    [/^批注里提到了你$/, function (m) { return 'You were mentioned in a comment'; }],
    [/^数据指纹变了：(.+)$/, function (m) { return 'Data fingerprint changed: ' + m[1]; }],
    [/^本次绑定的数据版本 (\w+) → (\w+)（行数 (\d+) → (\d+)），跨运行对比请注意口径。$/, function (m) {
      return 'Bound data version ' + m[1] + ' → ' + m[2] + ' (rows ' + m[3] + ' → ' + m[4] + '); mind comparability when comparing across runs.';
    }],
    [/^val\/acc=([\d.]+)，(\d+) 个种子标准差 ([\d.]+)，产物已归档。$/, function (m) {
      return 'val/acc=' + m[1] + ', std ' + m[3] + ' across ' + m[2] + ' seeds; artifacts archived.';
    }],
    [/^实验 (\d+)：(.+)$/, function (m) { return 'Experiment #' + m[1] + ': ' + m[2]; }],
    [/^(实验|项目|结论|运行|服务器|数据集|想法|文献) (\d+)$/, function (m) { return tr(m[1]) + ' ' + m[2]; }],
    [/^较 (.+)$/, function (m) { return 'vs ' + m[1]; }],
    [/^(\d{4}-\d{2}-\d{2})：无$/, function (m) { return m[1] + ': none'; }],
    [/^(\d{4}-\d{2}-\d{2})：有动作$/, function (m) { return m[1] + ': active'; }],
    [/^(\d+) 个管理员$/, function (m) { return m[1] + ' admin(s)'; }],
    [/^近 (\d+) 天活跃$/, function (m) { return 'Active in last ' + m[1] + ' days'; }],
    [/^占全部 (\d+)%$/, function (m) { return m[1] + '% of total'; }],
    [/^(\d+) 个实验$/, function (m) { return m[1] + ' experiment(s)'; }],
    [/^累计 (\d+)$/, function (m) { return 'Total ' + m[1]; }],
    [/^今日 ([+-]\d+)$/, function (m) { return 'Today ' + m[1]; }],
    [/^成功 (\d+) · 失败 (\d+)$/, function (m) { return m[1] + ' succeeded · ' + m[2] + ' failed'; }],
    [/^(\d+) 次已结束$/, function (m) { return m[1] + ' finished'; }],
    [/^(\d+) 个排队超 (\d+) 小时$/, function (m) { return m[1] + ' queued for over ' + m[2] + 'h'; }],
    [/^LLM (.+) · GPU (.*)$/, function (m) { return 'LLM ' + tr(m[1]) + ' · GPU ' + m[2]; }],
    [/^([\d.]+)w tok · ([\d.]+) 卡时$/, function (m) { return m[1] + 'w tok · ' + m[2] + ' GPU-h'; }],
    [/^沉睡 30 天 (\d+) 人 · 热力图近 30 天$/, function (m) {
      return 'Inactive 30 days: ' + m[1] + ' people · heatmap last 30 days';
    }],
    [/^(\d+) 人$/, function (m) { return m[1] + ' people'; }],
    [/^(\d+) 台 · (\d+) 台运行中$/, function (m) { return m[1] + ' hosts · ' + m[2] + ' running'; }],
    [/^(\d+) 天前$/, function (m) { return m[1] + ' days ago'; }],
    [/^(\d+) 天$/, function (m) { return m[1] + ' days'; }],
    [/^(\d+) 个模型 · 累计 (\d+) 次调用$/, function (m) { return m[1] + ' model(s) · ' + m[2] + ' calls total'; }],
    [/^(\d+) 次 · (.*) · (.*) · (\d+) 人$/, function (m) {
      return m[1] + ' calls · ' + m[2] + ' · ' + m[3] + ' · ' + m[4] + ' user(s)';
    }],
    [/^占总调用 (\d+)% · 最近 (\d+) 天前$/, function (m) { return m[1] + '% of calls · last ' + m[2] + ' days ago'; }],
    [/^Agent 任务 · (\d+) 完成$/, function (m) { return 'Agent tasks · ' + m[1] + ' done'; }],
    [/^([\d.]+) 分$/, function (m) { return m[1] + ' pts'; }],
    [/^Kaka 会话 · (\d+) 条消息$/, function (m) { return 'Kaka chats · ' + m[1] + ' messages'; }],
    [/^本区间 (\d+) 次失败 · 成功 run 中位时长 ([\d.]+)h$/, function (m) {
      return m[1] + ' failures this period · median successful run ' + m[2] + 'h';
    }],
    [/^(\d+) 次后续跑通$/, function (m) { return m[1] + ' later succeeded'; }],
    [/^累计结论 (\d+) · 本区间新增 (\d+)$/, function (m) {
      return 'Conclusions ' + m[1] + ' · new this period ' + m[2];
    }],
    [/^本区间 (\d+) 条审计$/, function (m) { return m[1] + ' audit entries this period'; }],
    [/^(\d+) \/ (\d+) 人$/, function (m) { return m[1] + ' / ' + m[2] + ' people'; }],
    [/^\+?([\d.]+) 协作$/, function (m) { return '+' + m[1] + ' collaboration'; }],
    [/^激活 ([\d.]+)h$/, function (m) { return 'activated ' + m[1] + 'h'; }],
    [/^连续 (\d+) 天$/, function (m) { return m[1] + ' day(s) in a row'; }],
    [/^单卡 ¥([\d.]+)\/小时$/, function (m) { return 'Single card ¥' + m[1] + '/hour'; }],
    [/^近 14 天：LLM (.*) · GPU (.*)（([\d.]+) 卡时）$/, function (m) {
      return 'Last 14 days: LLM ' + tr(m[1]) + ' · GPU ' + m[2] + ' (' + m[3] + ' GPU-h)';
    }],
    [/^近 7 天有活动$/, function (m) { return 'Active in last 7 days'; }]

  ];

  function matchPattern(raw) {
    for (var i = 0; i < PATTERNS.length; i++) {
      var m = raw.match(PATTERNS[i][0]);
      if (m) return PATTERNS[i][1](m);
    }
    return '';
  }

  function tr(s) {
    if (!s) return s;
    // T31：跨行文本节点逐行翻译（报告页有 "实测数据点 0 条；\n 未在指标中找到…" 这种节点）
    if (s.indexOf('\n') >= 0) {
      var lines = s.split('\n');
      var changed = false;
      for (var i = 0; i < lines.length; i++) {
        var one = tr(lines[i]);
        if (one !== lines[i]) { lines[i] = one; changed = true; }
      }
      return changed ? lines.join('\n') : s;
    }
    var raw = s.trim();
    if (!raw || !/[\u4e00-\u9fff]/.test(raw)) return s;   // 无中文，原样
    if (raw.indexOf('${') >= 0 || raw.indexOf('{{') >= 0 || raw.indexOf('{%') >= 0) return s; // 模板语法，跳过
    var MAP = global.I18N_MAP || {};                      // 按需加载完成后才有内容
    var en = MAP[raw];
    if (!en) en = matchPattern(raw);                      // T31：动态串模式兜底
    if (!en) return s;                                    // 无映射，保留中文
    if (s.charAt(0) === ' ' && s.charAt(s.length - 1) === ' ') return ' ' + en + ' ';
    return en;
  }

  // 记录文本节点/属性的原文，切回中文时精确还原，不再依赖整页刷新
  var origText = new WeakMap();
  var origAttr = new WeakMap();
  function translateTextNodes(root) {
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null, false);
    var node;
    while ((node = walker.nextNode())) {
      var parent = node.parentNode;
      // 用户创建的内容（标题、正文、日志、批注等）不参与翻译
      if (!parent || SKIP_TAGS[parent.nodeName] || parent.hasAttribute('data-i18n') ||
          (parent.closest && parent.closest('[data-i18n-raw]'))) continue;
      if (!origText.has(node)) origText.set(node, node.nodeValue);
      var original = origText.get(node);
      if (lang === 'en') {
        var en = tr(original);
        if (en !== node.nodeValue) node.nodeValue = en;
      } else if (node.nodeValue !== original) {
        node.nodeValue = original;
      }
    }
  }

  function translateAttrs(root) {
    var els = root.querySelectorAll ? root.querySelectorAll('*') : [];
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      ['title', 'placeholder', 'aria-label'].forEach(function (a) {
        var keyMap = { title: 'data-i18n-title', placeholder: 'data-i18n-ph', 'aria-label': 'data-i18n-aria' };
        if (el.hasAttribute(keyMap[a])) return;
        if (el.closest && el.closest('[data-i18n-raw]')) return;
        var v = el.getAttribute(a);
        if (!v) return;
        if (!origAttr.has(el)) origAttr.set(el, {});
        var store = origAttr.get(el);
        if (store[a] === undefined) store[a] = v;
        if (lang === 'en') {
          var en = tr(store[a]);
          if (en !== v) el.setAttribute(a, en);
        } else if (v !== store[a]) {
          el.setAttribute(a, store[a]);
        }
      });
    }
  }

  // I7：页面标题里的固定片段单独翻译；用户项目名 / 实验标题保持原样。
  // 只替换白名单片段，不把整段 title 丢给 tr()，避免误伤用户数据。
  var TITLE_FIXED = {
    '科研实验助手': 'Research Experiment Assistant',
    '项目管理': 'Project management',
    '搜索': 'Search',
    '服务器': 'Servers',
    '全部通知': 'All notifications',
    '设置': 'Settings',
    '运营看板': 'Operations dashboard',
    '审计日志': 'Audit log',
    '个人主页': 'Profile',
    '账号安全': 'Account security',
    '项目 / 工作区': 'Projects / Workspace',
    '介绍': 'Introduction',
    '实验日历': 'Experiment calendar',
    '知识库': 'Knowledge base',
    '回收站': 'Trash',
    '邀请加入项目': 'Invite to project',
    '跨实验对比': 'Compare experiments',
    '全部运行': 'All runs',
    '好友': 'Friends',
    '只读观察': 'Read-only observation',
    '终端': 'Terminal',
    '同行复核': 'Peer review',
    '人工评估': 'Human evaluation',
    '项目观察': 'Project observation',
    '实验报告': 'Experiment report',
    '请好友复核': 'Request peer review',
    '链接已失效': 'Link expired',
    '登录': 'Sign in',
    '注册账号': 'Create account',
    '找回密码': 'Recover password',
    '设置新密码': 'Set new password',
    '两步验证': 'Two-factor verification',
    '实验 #': 'Experiment #'
  };
  var titleOrig = document.title;
  var titleApplied = titleOrig;

  function translateTitle(s) {
    if (!s) return s;
    var parts = String(s).split(' · ');
    for (var i = 0; i < parts.length; i++) {
      var cal = parts[i].match(/^(.+?)\s*的日历$/);
      if (cal) { parts[i] = cal[1] + "'s calendar"; continue; }
      if (TITLE_FIXED[parts[i]]) parts[i] = TITLE_FIXED[parts[i]];
    }
    return parts.join(' · ');
  }

  function applyTitle() {
    // 记录运行时可能被改写的原始标题；切回中文时精确还原。
    if (document.title !== titleOrig && document.title !== titleApplied) titleOrig = document.title;
    var next = lang === 'en' ? translateTitle(titleOrig) : titleOrig;
    if (document.title !== next) document.title = next;
    titleApplied = next;
  }

  function apply() {
    document.documentElement.lang = lang;
    applyTitle();
    // 1) 显式 key 的文案（优先级最高，保留原机制）
    document.querySelectorAll('[data-i18n]').forEach(function (el) {
      var v = t(el.getAttribute('data-i18n'), el.textContent);
      if (el.textContent !== v) el.textContent = v;
    });
    document.querySelectorAll('[data-i18n-ph]').forEach(function (el) {
      el.setAttribute('placeholder', t(el.getAttribute('data-i18n-ph'), el.getAttribute('placeholder') || ''));
    });
    document.querySelectorAll('[data-i18n-title]').forEach(function (el) {
      el.setAttribute('title', t(el.getAttribute('data-i18n-title'), el.getAttribute('title') || ''));
    });
    document.querySelectorAll('[data-i18n-aria]').forEach(function (el) {
      el.setAttribute('aria-label', t(el.getAttribute('data-i18n-aria'), el.getAttribute('aria-label') || ''));
    });
    // 2) 运行时整句映射：英文翻译 / 中文还原原文
    translateTextNodes(document.body);
    translateAttrs(document.body);
    // 3) 语言按钮标签：英文模式不出现中文字
    document.querySelectorAll('[data-i18n-toggle]').forEach(function (btn) {
      btn.textContent = (lang === 'en') ? 'EN' : '文';
    });
    global.dispatchEvent(new CustomEvent('i18n:change', { detail: { lang: lang } }));
  }

  function set(next) {
    if (!DICT[next]) return;
    lang = next;
    try { localStorage.setItem(KEY, next); } catch (e) { /* noop */ }
    if (next === 'en' && !global.I18N_MAP) {
      // 先翻显式 key，映射表到位后再整页重跑（动态串要它才翻得出来）
      apply();
      loadMap(apply);
      return;
    }
    apply();
  }

  function toggle() { set(lang === 'zh-CN' ? 'en' : 'zh-CN'); }

  function initLangButton() {
    document.querySelectorAll('[data-i18n-toggle]').forEach(function (btn) {
      if (btn.dataset.bound) return;
      btn.dataset.bound = '1';
      btn.setAttribute('aria-label', t('a11y.langSwitch'));
      btn.onclick = toggle;
    });
  }

  function applyDataI18n(root) {
    if (!root) return;
    if (root.nodeType === 1 && root.hasAttribute && root.hasAttribute('data-i18n')) {
      var v = t(root.getAttribute('data-i18n'), root.textContent);
      if (root.textContent !== v) root.textContent = v;
    }
    var els = root.querySelectorAll ? root.querySelectorAll('[data-i18n],[data-i18n-ph],[data-i18n-title],[data-i18n-aria]') : [];
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.hasAttribute('data-i18n')) {
        var v2 = t(el.getAttribute('data-i18n'), el.textContent);
        if (el.textContent !== v2) el.textContent = v2;
      }
      if (el.hasAttribute('data-i18n-ph')) el.setAttribute('placeholder', t(el.getAttribute('data-i18n-ph'), el.getAttribute('placeholder') || ''));
      if (el.hasAttribute('data-i18n-title')) el.setAttribute('title', t(el.getAttribute('data-i18n-title'), el.getAttribute('title') || ''));
      if (el.hasAttribute('data-i18n-aria')) el.setAttribute('aria-label', t(el.getAttribute('data-i18n-aria'), el.getAttribute('aria-label') || ''));
    }
  }

  function bindRepaint() {
    global.addEventListener('i18n:repaint', function (e) {
      var el = e.detail && e.detail.el;
      if (el && lang === 'en') { applyDataI18n(el); translateTextNodes(el); translateAttrs(el); }
    });
  }

  function watchDom() {
    if (!global.MutationObserver) return;
    var pending = false;
    var obs = new MutationObserver(function (muts) {
      if (lang !== 'en' || pending) return;
      pending = true;
      setTimeout(function () {
        pending = false;
        // 整页重扫：动态面板常用 innerHTML 整块替换，addedNodes 只含顶层容器，
        // 逐节点遍历容易遗漏深层文本。这里直接对 body 做一次完整翻译。
        applyDataI18n(document.body);
        translateTextNodes(document.body);
        translateAttrs(document.body);
      }, 0);
    });
    // characterData 必须监听：统计条这类元素是用 textContent 改已有文本节点的，
    // 只监听 childList 会让「1 条记录」这种动态数字串永远停在中文。
    obs.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
  }

  function boot() {
    initLangButton();
    bindRepaint();
    apply();
    if (lang === 'en' && !global.I18N_MAP) loadMap(apply);   // T30：英文才拉映射表
    watchDom();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  // T31：英文模式下还残留的中文（未 key 化、也没进映射表的串）。
  // 控制台执行 I18n.missing() 即可拿到清单，逐条补 data-i18n 或 i18n.map.js。
  function missing() {
    if (lang !== 'en') return [];
    var out = [];
    var seen = {};
    function push(raw) {
      var s = String(raw == null ? '' : raw).replace(/\s+/g, ' ').trim();
      if (!s || s.length > 120) return;
      if (!/[\u4e00-\u9fff]/.test(s)) return;
      if (s.indexOf('${') >= 0 || s.indexOf('{{') >= 0 || s.indexOf('{%') >= 0) return;
      if (seen[s]) return;
      seen[s] = 1;
      out.push(s);
    }
    if (document.body) {
      var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null);
      var node;
      while ((node = walker.nextNode())) {
        var p = node.parentNode;
        if (!p || SKIP_TAGS[p.nodeName]) continue;
        if (p.closest && p.closest('[data-i18n-raw]')) continue;
        push(node.nodeValue);
      }
      var attrs = ['placeholder', 'title', 'aria-label'];
      document.querySelectorAll('[placeholder],[title],[aria-label]').forEach(function (el) {
        attrs.forEach(function (a) { push(el.getAttribute(a)); });
      });
    }
    return out;
  }

  global.I18n = {
    t: t,
    set: set,
    toggle: toggle,
    get lang() { return lang; },
    apply: apply,
    missing: missing,
    loadMap: loadMap,
    languages: ['zh-CN', 'en']
  };
})(window);
