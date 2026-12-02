# MMY-ActionFileSync 后续工作交接方案(切换到反重力 Antigravity)

- 编写日期:2026-12-02
- 分支:`refactor/ui-v0.3`(未合并到 `main`)
- 最后一次**提交**:`475673e`(2-3a 目标目录防错拆分)
- 当前工作区状态:**2-3b 的代码已经写好,但还没有提交**(见下方「立刻要做」)

> 这份文档是给接下来在 Antigravity 里继续开发的 Agent 看的交接说明,把它整段贴给 Agent 当作任务说明即可。如果你(用户)自己在 Antigravity 里操作,也可以照着这份文档逐项推进。

---

## 一、立刻要做:先处理没提交的 2-3b

2026-11-26 那次会话里,委托 Codex 做了"拆分控制器(2/5):传输协调"(2-3b),Codex 已经改好代码、测试通过(214 个全部 OK),但用户切换到 Antigravity 之前**没有执行 `git commit`**。也就是说现在工作区里的改动还没有存进 git 历史。

**第一步必须做的事:**

```powershell
cd D:\GitWork\MMY-ActionFileSync

# 1. 确认当前在 refactor/ui-v0.3 分支,且下面列出的文件处于「已修改未提交」
git status
#    预期会看到: controllers/main_controller.py、controllers/transfer_coordinator.py(新文件)、
#    tests/test_ui_workflow.py、CHANGELOG.md、开发文档/MMY-ActionFileSync_第一性原理分析与优化方案.md

# 2. 跑一次全部测试,确认还是全部通过(应为 214 个 OK)
.venv\Scripts\python.exe -m unittest discover -s tests

# 3. 打开程序,实际做一次传输(用测试目录,不要用正式 SVN 目录),确认:
#    - 点「传输预览并开始」时鼠标会短暂变成等待状态,然后弹出确认窗口
#    - 传输过程中进度条和日志正常滚动
#    - 传完后日志显示「传输完成，正在重新扫描」并自动刷新
#    - 传输途中点「取消传输」能正常取消,不会崩溃
.venv\Scripts\python.exe -m main

# 4. 都正常后提交
git add controllers tests CHANGELOG.md 开发文档
git commit -m "refactor: 拆分控制器(2/5) 传输协调移到 controllers/transfer_coordinator.py"
```

**这一步为什么要单独强调:** 这次拆分踩过一个坑,务必了解——见下面「二、必须记住的一条教训」。如果测试跑不过或传输时崩溃,先看是不是这条教训没处理好,而不是从头重写。

---

## 二、必须记住的一条教训(极其重要,后续每一步拆分都要应用)

**现象:** 把"传输协调"从主控制器拆成独立类后,第一次运行测试时程序直接原生崩溃(Windows 退出码 `-1073741819`,即访问冲突)。

**原因:**
- 传输是在后台线程里跑的,过程中会不断发出"进度变了""文件复制完了"之类的 Qt 信号。
- 拆分前,这些信号接到 `MainController` 的方法上。`MainController` 继承自 `QMainWindow`,是一个住在**主线程**的 Qt 对象,所以 Qt 会自动把回调安全地转回主线程执行。
- 拆分后,新建的协调器类一开始只是普通 Python 类(没有继承 `QObject`)。Qt 把信号连到"非 QObject 的可调用对象"时,不知道该把回调送到哪个线程,结果回调直接在**后台线程**里跑,而回调里又去操作界面控件(进度条、日志面板)——**界面控件只能在主线程操作**,于是程序崩溃。

**修法(已验证有效,后续新建协调器类都要照做):**
1. 新协调器类必须继承 `QObject`:`class XxxCoordinator(QObject):`,`__init__` 里 `super().__init__(host)`(把主控制器设为 parent,这样它住在主线程、生命周期跟主窗口绑定)。
2. 所有接收后台线程信号的回调方法,加上 `@Slot(参数类型...)` 装饰器,参数类型要和对应 Worker 里 `Signal(...)` 的定义完全一致。
3. 文件开头的说明注释里写清楚这条原因,免得以后又有人(或 Agent)拆出一个不继承 QObject 的协调器类。
4. 加一个测试断言:`controller.xxx_coordinator.thread() is controller.thread()`,确保协调器住在主线程。

**不需要这条教训的情况:** 如果新拆出来的类**完全不接收后台线程的信号**(比如 2-3a 的 `TargetGuard`,它只在主线程的用户操作里被调用,没有 worker 信号连到它上面),就不需要继承 QObject。判断标准是:这个类的方法有没有被 `worker.xxx_signal.connect(self._on_xxx)` 这样连接过。

---

## 三、本项目的工作规则(Antigravity 的 Agent 也要遵守)

这些是之前几轮开发里反复验证、要求遵守的规则,写给接手的 Agent:

1. **用户代码能力只是入门水平**,所有新代码都要有**中文引导注释**,讲清楚"这段在做什么、为什么这样写",不要写没注释的"聪明代码"。风格参考 `controllers/target_guard.py`。
2. **每条语句单独一行**,不要用分号把多条语句挤在一行,不要把长参数列表硬塞成两三行短行。Codex 第一次交付时因为这个被打回重写过。
3. **拆分类重构时,行为必须和原来完全一致**——文案、判断顺序、调用顺序、日志级别都要逐字核对原版代码,不能借机"顺手改进"。真正要改行为的任务会单独说明。
4. **改动前先跑一次测试记基线,改完再跑一次对比**,只看是否有新增失败,不能通过删除或放宽已有测试来让测试通过。
5. **文本文件统一用 LF 换行**(项目 `.gitattributes` 已规定),不要有 BOM。`.bat` 文件例外,保持 CRLF。
6. **以下 4 个文件没有读写权限,也可能打不开,统一跳过、不要碰**:
   - `adapters/atlas_folder_adapter.py`
   - `services/atlas_scan_service.py`
   - `utils/atlas_naming.py`
   - `tests/test_atlas_support.py`
7. **不要自己执行 `git commit` / `git push`**——每一步改完让用户自己在界面上手动验证后再提交(除非用户明确要求 Agent 直接提交)。
8. 当前分支是 `refactor/ui-v0.3`,**不要合并到 `main`**,除非用户明确要求。
9. 涉及 SVN 命令行(`svn status` / `svn info`)的功能,要考虑用户电脑上**可能没有装命令行工具**的情况,找不到命令时要跳过检查并提示原因,不能让程序报错或卡死。

---

## 四、整体进度总览

| 阶段 | 内容 | 状态 |
|---|---|---|
| 阶段 1(快速修正) | 统一用词、补筛选项、画布改中性背景、工具菜单、版本号与 CHANGELOG | ✅ 全部完成并提交 |
| 阶段 1 追加 | 覆盖前检查 SVN 本地修改、表格列宽可拖动、禁用按钮变灰 | ✅ 全部完成并提交 |
| 2-1 勾选状态仓库 | `models/selection_store.py` | ✅ 已提交(`9290037`) |
| 2-2 设置统一入口 | `utils/app_settings.py` | ✅ 已提交(`4c51612`) |
| 2-3a 目标目录防错 | `controllers/target_guard.py` | ✅ 已提交(`475673e`) |
| **2-3b 传输协调** | `controllers/transfer_coordinator.py` | ⚠️ **代码已写好、测试通过,但未提交** — 见第一节 |
| 2-3c 扫描协调 | `controllers/scan_coordinator.py`(待建) | ⏳ 未开始 |
| 2-3d 常用/最近目录 | `controllers/path_presets.py`(待建) | ⏳ 未开始 |
| 2-3e 控制器改为组合而非继承 | `MainController` 不再 `class MainController(MainWindow)` | ⏳ 未开始 |
| 阶段 3 核心交互 | 动作 × 朝向矩阵、默认差异叠加、帧时间轴 | ⏳ 未开始,依赖阶段 2 全部完成 |
| 阶段 4 补全流程 | 衔接 TortoiseSVN 提交、传输历史、配置外置 | ⏳ 未开始(「覆盖前检查 SVN 本地修改」已在阶段 1 追加里完成) |

---

## 五、接下来按顺序做什么

### 第 1 步(已在上面说明):验证并提交 2-3b

### 第 2 步:2-3c 扫描协调

把下面这些方法从 `main_controller.py` 搬到新文件 `controllers/scan_coordinator.py`(当前所在行号,供参考,实际搬运前先重新定位):

- `refresh_compare`、`on_sync_options_changed`(注意这个方法里有一段只和 UI 资源模式切换有关的逻辑,和"扫描"强相关,应该搬;但它也调用了 `self.target_guard.update_warning()`,搬过去后记得保留这次调用)
- `on_conflict_target_selected`、`cancel_scan`
- `_on_compare_finished`(74 行,是扫描完成后最核心的一段,包含状态文案拼接)、`_is_same_directory`、`_on_worker_failed`、`_run_pending_refresh`
- `on_action_selected`、`_on_compass_direction_clicked`、`_on_jump_filter_relaxed`、`_update_direction_context`
- `on_selection_changed`、`load_previews`、`_start_preview_worker`、`_on_preview_finished`、`_on_preview_failed`

**注意:**
- `refresh_compare` 里创建 `ScanWorker` 并调用 `self._run_worker(worker, ...)`——`_run_worker` 这个通用线程管理方法**留在主控制器**,新协调器通过 `host._run_worker(...)` 调用,不要重复实现。
- `_on_compare_finished` 和 `_on_worker_failed` 是 `ScanWorker.finished` / `failed` 信号的回调,**按第二节的教训,新协调器必须继承 QObject 并给这两个方法加 `@Slot`**。
- `_on_preview_finished` / `_on_preview_failed` 同理是 `PreviewWorker` 信号的回调,也需要 `@Slot`。
- 兼容测试要求保留可调用的旧名字(先搜索 `tests/` 目录确认实际用到了哪些,参照 2-3a/2-3b 的做法在主控制器上留一行转调的薄方法)。目前已知至少要保留:`refresh_compare`、`_scan_in_progress`(这是状态字段,不是方法,留在主控制器)、`_on_compare_finished` 可能被某些 UI 测试直接调用,需要搬之前先搜索确认。
- 和 2-3a/2-3b 一样,新协调器完成后在 `tests/test_ui_workflow.py` 里仿照 `test_transfer_coordinator_lives_in_controller_thread` 加一条"住在主线程"的测试,以及仿照 `test_transfer_coordinator_is_split_out_of_controller` 加一条"方法已搬走"的测试。
- 完成后更新 `CHANGELOG.md`(「未发布」→「内部重构」小节)和方案文档里 2-3c 的勾选项。

### 第 3 步:2-3d 常用目录与最近目录

把这些方法搬到 `controllers/path_presets.py`:

- `on_paths_changed`、`_target_root`、`_on_preview_path_dropped`、`_append_recent`、`_refresh_recent_menus`
- `switch_to_pinned_target`、`toggle_pin_current_target`、`add_pinned_target`、`pin_target_path`、`unpin_target_path`、`move_pinned_target`、`_save_pinned_targets`
- `_restore_recent_paths`、`_restore_sync_options`(这个同时涉及同步模式,是否要拆到这里还是留在主控制器,搬之前先确认 2-3c 有没有需要同一处理的逻辑重叠)
- 备份设置相关的 `_restore_backup_config`、`_on_backup_config_changed`、`_open_backup_dir`、`_reset_backup_dir`(这几个和路径关系不大,也可以考虑单独拆成 `controllers/backup_settings.py`,由你/Agent 根据实际代码量判断是否值得单独拆,不强制)

**这一块不接收后台线程信号**(都是用户点击按钮触发的),按第二节的判断标准,**不需要继承 QObject**,可以像 `target_guard.py` 一样是普通类。

### 第 4 步:2-3e 控制器改为"组合"而不是"继承"

目前 `class MainController(MainWindow):`,控制器本身就是窗口,这是本项目架构体检里指出的核心问题之一。目标是改成:

```python
class MainController:
    def __init__(self):
        self.window = MainWindow()
        self.state = AppState(...)
        self.target_guard = TargetGuard(self)
        self.transfer_coordinator = TransferCoordinator(self)
        self.scan_coordinator = ScanCoordinator(self)
        self.path_presets = PathPresets(self)
        ...
```

这一步改动面最大(所有 `self.xxx` 访问窗口控件的地方都要改成 `self.window.xxx`,或者在 `MainController` 上转发常用属性),建议：
- 先确认 2-3a~2-3d 全部完成、测试稳定之后才做;
- 做之前专门开一次会话,先只读分析改动范围和风险,出一个详细方案给用户确认,再动手,不要一次性大改;
- 这一步完成后,`main.py` 里创建窗口的代码也要相应调整(目前大概率是 `window = MainController(); window.show()`,改成组合模式后入口写法会变)。

### 第 5 步:阶段 3——动作 × 朝向矩阵

依赖阶段 2 全部完成(矩阵视图会同时读写勾选状态,必须确保勾选状态只有一份,也就是 `SelectionStore`,这个已经在 2-1 做好了,可以提前开始设计,但完整实现建议等 2-3 系列拆分完成、代码结构更清晰之后再做)。

具体交互设计见 `开发文档/MMY-ActionFileSync_第一性原理分析与优化方案.md` 第三节和配套的 `开发文档/MMY-ActionFileSync_新布局示意.html`(可交互示意图,双击用浏览器打开)。核心是:
- 用"动作 × 朝向"二维矩阵替代现在的朝向按钮行 + 动作按钮行 + 清单表格;
- 筛选(胶囊按钮)和勾选(格子里的复选框、行头、列头)在外观上要明显区分,避免阶段 1 之前发现的"筛选和勾选长得一样导致误操作"问题;
- 预览区默认进入"差异叠加"模式,帮用户直接看出变化区域;帧时间轴标出哪些帧有变化。

### 第 6 步:阶段 4——补全流程

- **衔接 TortoiseSVN 提交**:传输完成后,主按钮变成"在 TortoiseSVN 中提交这 N 个文件…",调用 `TortoiseProc.exe /command:commit /path:"文件1*文件2"` 打开提交窗口(只打开窗口,不自动提交)。
- **传输历史与一键回滚**:记录每次传输的时间、文件清单和对应备份 zip 路径,"工具"菜单里加"传输历史"。
- **配置外置**:默认备份目录(`D:/GitWork/MiaoSpritesPackage/备份`)和预置的 3 个常用目录目前写死在 `utils/pinned_paths.py` / `services/backup_service.py` 里,改成首次启动时引导设置,方便这个 MIT 开源项目被其他人使用。
- "覆盖前检查 SVN 本地修改"这一项**已经在阶段 1 追加里完成**,不用重做。

---

## 六、给 Antigravity 的 Agent 的建议开场指令(可直接复制使用)

> 项目在 `D:\GitWork\MMY-ActionFileSync`,当前分支 `refactor/ui-v0.3`。请先执行 `git status` 和 `git log --oneline -5` 确认当前状态与本文档描述一致(如果不一致,先暂停并汇报差异,不要假设文档是最新的)。然后按本文档「五、接下来按顺序做什么」的顺序,从未完成的第一步开始,一步一步做,每步做完跑 `.venv\Scripts\python.exe -m unittest discover -s tests` 确认全部通过,再汇报结果等待确认,不要自己 commit。所有新代码按本文档「三、工作规则」执行。

---

## 七、还没确认的事项

- 2-3b 的改动在你电脑上验证通过没有(第一节的 3 个手动检查项),如果已经验证过且提交了,请忽略第一节,直接从第 2 步开始。
- `_restore_sync_options` 到底该归入 2-3c(扫描/模式)还是 2-3d(路径设置),需要实际看代码后再定,文档里已标注。
- 2-3e 的具体改法建议单独开一次只读分析的会话,不要在拆分 2-3c/2-3d 的同一个任务里直接动手做。
