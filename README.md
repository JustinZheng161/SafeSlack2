# SafeSlack2 | 食援时效调度

**先送得更多，再给最紧的一单留时间。**

SafeSlack2 是 SafeSlack 的独立参赛演示版。它根据已确认的交接截止时间、接收点容量与开放时间、车辆容量与可用时段，生成食品捐赠交接计划。除了送达份数，还展示**最小有效缓冲**和**固定方案遇到延迟后仍可按时交接的份数**。

- **问题：**「最近」不等于「还能准时交接」。接收机构满额、关闭或同一车辆前一单延迟都可能拖累后续任务。
- **做法：**输入需要人工确认，调度由 OR-Tools CP-SAT 和四种启发式计算，不让文本模型作出派车决定。
- **输出：**同一合成场景下比较七种方法、查看车辆位置回放和逐单时间，并对固定方案做 +15 分钟扰动测试。
- **边界：**所有随附场景、点位和结果都是合成演示，不代表实际配送成效。本工具不测食品状态、不推断食用时限、不提供食品安全认证。

## 快速运行 | Quick start

测试环境：Python 3.12、OR-Tools 9.15.6755。依赖安装需要联网；安装后运行、回放与自定义重算均在本地完成，不需要账号、地图服务或 API 密钥。

```sh
python -m venv .venv
# macOS/Linux: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python run.py
```

使用终端打印的本机地址。第一次运行先用种子 0 计算四个内置场景。程序只监听 `127.0.0.1`；它是评审用本地原型，不是公网上线服务。不自动打开浏览器：`python run.py --no-browser`。重跑内置结果：`python run.py --rebuild`。看板模板更新后，下次启动会刷新较旧的本机看板。

## 三分钟体验 | Three-minute walkthrough

1. **人工确认闸门：**运行 `python demo_intake.py ambiguous`。输入写「今晚之前」，程序不会猜具体截止时刻。改跑 `python demo_intake.py explicit`，即使能提取 14:00 和 16:00，待确认记录仍是 `confirmed=false`。竞赛版的这两条例子调用离线规则，不假装执行云端模型。
2. **在线重算（本机）：**点「自定义数据」，粘贴 [samples/demo.json](samples/demo.json)，再点「运行调度」。样例有两笔已确认（合计 55 份）和一笔待确认（D03，40 份）。可在「调度明细」检查 D03 没有进计划。把合成样例里的 D03 标作已确认会重新计算；真实业务里只能由授权人员核对数值及来源后做此操作。
3. **用回放比较方案：**选 S2（紧交接窗口）。可点右侧交接时间点高亮对应示意路线，或用键盘操作回放进度和方案卡。手机上调度表可以横向滚动。普通 SafeSlack 偏向安排更多份数，SafeSlack-R 会留车辆间隔，在同一冻结回放下可能保住更多交接，代价是原定计划份数降低。两项指标分别记录，不把某一组结果概括成全面优势。


## 技术与指标 | Technique

- **七种方案：**最近可行机构（Nearest）、最早截止（EDF）、最小缓冲启发式（Greedy-Slack）、后悔值插入（Regret-2）、SafeSlack、保留车辆间隔的 SafeSlack-R、增加经验尾部风险项的 SafeSlack-CVaR。实际状态区分启发式、可行未证最优和已证明最优。CP-SAT 每阶段有时限，运行环境变化可能改变有时限的可行结果。
- **有效缓冲：**取「交接截止或接收关闭中较早的时刻，减实际交接时刻」和「车辆可用结束减返回时刻」的较小值。不是食品本身的安全时长。
- **固定方案 +15 分钟：**不重新求解，按既有任务顺序把合成延迟传给同车后续任务，再统计按时交接份数。不是交通预报或现场验证。
- **自然语言：**原模块保留可选模型提取与解析回退；演示默认完全离线，只有候选结果，不能自动确认。网页端不调用付费模型，也不发送捐赠文本。时间和单位需要人工核对。

一次种子 0、S2 紧窗口的生成记录（四个场景中的例子，不是总体结论）：

| 方案 | 原计划交接 | 固定方案 +15 分钟后保留 | 计划规则违例 |
| --- | ---: | ---: | ---: |
| SafeSlack | 186 份 | 53 份 | 0 |
| SafeSlack-R | 160 份 | 96 份 | 0 |

## 验证及文件 | Verification

```sh
python -m unittest discover -s tests -v
python web/build_dashboard.py --all --seed 0 --time-limit 1
```

- `safeslack/`：上游核心、约束、指标、回放和候选提取。此参赛版保留既有求解器，不把它称作在比赛现场从零开发。
- `web/`、`run.py`：离线示意底图、场景回放和本机重算。
- `samples/demo.json`：可复用合成演示输入。
- `tests/`：核对确认闸门、七种方法、模拟延迟和本机接口。
- `LICENSE`：原项目 MIT 许可证及版权声明；第三方运行依赖按各自许可证安装，人工作品或数据不随仓库发布。

**English summary.** SafeSlack2 prototypes time-window dispatch for food rescue. It schedules only confirmed quantities and handoff windows, independently verifies the plan, and makes the trade-off between scheduled volume and delay retention visible. The repository is a curated demonstration of the existing SafeSlack project; all included inputs and charts are synthetic.

### 本机运维检查

- `GET /healthz` 检查监听进程；`GET /readyz` 检查看板文件和求解器依赖，未就绪返回 HTTP 503。两者也支持 HEAD。
- `python run.py --port 0 --no-browser` 让操作系统直接分配本机端口；端口以终端打印的实际地址为准，适合自动验收。未指定端口时直接依次绑定 8000–8119，不先探测再绑定。
- 新看板生成成功才替换原文件；生成失败保留上次的完整看板。自定义求解不写回看板、不落盘，也不在运行日志中记录请求体；不要拿真实捐赠地址或人员信息做比赛演示。
- 本机 HTTP 不是多租户服务。部署到机构网络前仍须实现并验收账号认证、角色审批、数据留存、备份恢复和实地调度流程；不要直接暴露这个入口。

本机短时并发拥挤时，已接收的求解请求受同一求解锁约束；忙碌时返回 429，不绕开本机资源限制。
