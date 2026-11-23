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
      'nav.hosts': '服务器',
      'nav.terminal': '终端',
      'nav.profile': '个人主页',
      'nav.settings': '设置',
      'nav.logout': '退出',
      'brand.name': '科研实验助手',
      'footer.local': '本地运行 · 仅监听 127.0.0.1 · 数据存于 data/',
      'a11y.skip': '跳到主要内容',
      'a11y.langSwitch': '切换语言 / Switch language',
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
      'terminal.readonly': '只读观察',
      'terminal.sideToggle': '侧边栏',
      'terminal.reconnect': '重连',
      'terminal.switchHost': '换服务器',
      'terminal.retry': '重新连接',
      'terminal.sideTabs': '侧边栏',
      'terminal.tabStats': '监控',
      'terminal.tabUpload': '上传',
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
      'terminal.tabFiles': '文件',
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
      'nav.hosts': 'Servers',
      'nav.terminal': 'Terminal',
      'nav.profile': 'Profile',
      'nav.settings': 'Settings',
      'nav.logout': 'Log out',
      'brand.name': 'Research Assistant',
      'footer.local': 'Runs locally · binds 127.0.0.1 only · data in data/',
      'a11y.skip': 'Skip to main content',
      'a11y.langSwitch': '切换语言 / Switch language',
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
      'terminal.readonly': 'Read-only',
      'terminal.sideToggle': 'Sidebar',
      'terminal.reconnect': 'Reconnect',
      'terminal.switchHost': 'Switch server',
      'terminal.retry': 'Reconnect',
      'terminal.sideTabs': 'Sidebar',
      'terminal.tabStats': 'Stats',
      'terminal.tabUpload': 'Upload',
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
      'terminal.tabFiles': 'Files',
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

  var MAP = global.I18N_MAP || {};       // zh -> en 整句映射
  var SKIP_TAGS = { SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEXTAREA: 0, CODE: 0 };

  function tr(s) {
    if (!s) return s;
    var raw = s.trim();
    if (!raw || !/[\u4e00-\u9fff]/.test(raw)) return s;   // 无中文，原样
    if (raw.indexOf('${') >= 0 || raw.indexOf('{{') >= 0 || raw.indexOf('{%') >= 0) return s; // 模板语法，跳过
    var en = MAP[raw];
    if (!en) return s;                                    // 无映射，保留中文
    if (s.charAt(0) === ' ' && s.charAt(s.length - 1) === ' ') return ' ' + en + ' ';
    if (s.indexOf('\n') >= 0) return s.replace(raw, en);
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

  function apply() {
    document.documentElement.lang = lang;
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
    obs.observe(document.documentElement, { childList: true, subtree: true });
  }

  function boot() {
    initLangButton();
    bindRepaint();
    apply();
    watchDom();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }

  global.I18n = {
    t: t,
    set: set,
    toggle: toggle,
    get lang() { return lang; },
    apply: apply,
    languages: ['zh-CN', 'en']
  };
})(window);
