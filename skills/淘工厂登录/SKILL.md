---
name: taogongchang-login
description: 淘工厂登录与会话验证。Magpie在当前浏览器处理真实登录表单，官方Playwright Extension获取含HttpOnly的Cookie，Python接口继续业务。单公司执行期内存复用会话，子进程共享、不落盘；连接失败不等于未登录。
---

# 淘工厂登录（登录恢复与 token 获取）

## 多账号硬门禁（必须遵守）

- 每家公司的任何业务请求/导出任务创建前，包括多公司批次的首家公司，必须在自己的 Magpie 新标签页检查登录状态并完成本轮目标账号登录，再重新建立该公司的 SessionScope。页面有任何登录信息时先真实退出；明确未登录时直接登录目标账号。不得仅因先前登录态有效、cookie仍可用或批次已续跑而跳过门禁。
- **不要求、不尝试核对登录公司的名称、简称、手机号或账号归属。** 对首家公司及每次切换，若页面显示存在任何登录公司/登录信息，必须先在自己的页真实退出，再登录当前目标账号；若明确未登录则直接登录目标账号。状态模糊就停止排查，不创建任务。登录后必须通过服务端 `check_session`；该检查仅证明会话有效，不证明公司身份。
- 登录门禁失败/无法退出/服务端验证失败时，禁止创建导出任务；仅在当前目标账号已按既定流程登录、并通过本次服务端门禁后继续。切换下一家时先结束旧scope，退出旧会话，登录下一家，再通过服务端门禁。
- 换号时不得把预填字段有值视为目标账号已就绪。用户在官方表单完成登录时，应确认选用本轮目标账号。若当前工具允许代填，清空并填写本轮明确给定的账号与密码，填密码前清掉账号输入触发的新自动填充。本轮已提供的凭据须贯穿整个任务保持可取用；上下文压缩后，允许通过会话上下文恢复工具在内存中恢复本轮用户原始消息并使用其凭据，禁止恢复到文件或向用户回显密码。只有原始消息确实无法取回时才请用户本人登录。

> **自动登录是默认动作。用户已提供本轮目标账号和密码时，只要当前工具允许代登录，agent 必须主动填写并提交官方登录表单，无需再次确认。** 首家公司也必须在新建页检查：未登录时直接登录，已有会话时先真实退出，再登录目标账号。换号同样适用。提交后必须验证服务端登录态。若页面要求验证码、短信、滑块或二次验证，或当前浏览器工具要求本人登录，由用户完成相应页面操作后继续。已提供的凭据无需重发。下文代填和提交步骤均以当前工具权限为前提。

## 用途与环境

用于登录淘工厂/天猫、检查登录态、获取 XSRF，或供其他 skill 在调用接口前取得会话。
默认 `--transport auto` 使用官方 Playwright Extension（预先安装扩展和本机缓存的 `@playwright/mcp@0.0.84`，脚本不联网安装）。只连接当前已打开的 macOS Chrome / Windows Edge，不新开实例或 profile。`playwright` 显式选择同一路径；`cookie` 保留旧本地库读取兼容；`bridge` 仅为 playwright 的兼容别名，非空 bridge-url 明确拒绝。

## 前置条件：Magpie与Playwright分别准备

开始前确认以下条件，缺失就停止并指导配置，不能把插件未连接解释为未登录：

1. **浏览器**：仅支持当前已打开的macOS Chrome或Windows Edge；两种插件必须安装/启用在同一浏览器、同一用户profile，不能让Magpie登录一个profile、Playwright从另一个profile取Cookie。不新开浏览器实例或profile。
2. **Magpie浏览器插件**：安装并启用Magpie Browser扩展，连接当前使用的Magpie/DSH工具端；用`browsers`确认目标浏览器在线。负责真实页面点击和登录表单；只有安装插件但工具端未连接，仍不满足条件。
3. **Playwright浏览器插件**：安装并启用官方Playwright Extension；本机Node/npm可用且`@playwright/mcp@0.0.84`已缓存（适配器使用offline模式，不自动联网安装）。此扩展与Magpie扩展不同，不能互相替代。
4. **配置Playwright扩展令牌**：从该浏览器profile的官方扩展连接界面取得令牌，私密配置`PLAYWRIGHT_MCP_EXTENSION_TOKEN`，或写入当前用户的`~/.config/tgc-playwright/extension-token`（Windows同样按用户主目录解析）。环境变量优先；POSIX令牌目录0700、文件0600，拒绝符号链接及不安全文件权限。Windows使用当前用户私有目录并限制ACL；脚本不自动修改ACL。令牌不放技能文档、命令参数、仓库、聊天或普通日志。未配置令牌时官方扩展可能要求每次人工授权；无人值守/减少重复确认必须先完成令牌配置。令牌无效或轮换后重新私密配置，不绕过授权。
5. **业务登录与依赖**：扩展令牌只授权浏览器连接，不等于淘工厂/ERP已登录；仍需验证服务端登录态。Python 3.11+及业务所需依赖可用。验证码、短信、风险校验由用户完成。

不要在回复中展示已有令牌。只报告插件是否在线、令牌是否已配置等布尔状态，不读取回显令牌内容。

## 1. 先运行登录态闸门，判据来自服务端

```bash
python3 <skill目录>/scripts/ensure_login.py
```

- 登录闸门只验证当前会话的服务端登录态（`check_session`）；**不对比**已登录公司的名称或手机号（`--expect-company` / `--expect-account` 仅保留为忽略的兼容参数）。
- 退出码 `0`：登录态有效（`loggedIn: true`），可继续业务。
- 退出码 `3`：需要恢复登录。`no-cookie` / `no-session` 表示尚未取得可用会话，按下面固定恢复路线处理；不得把插件未连接解释为未登录。
- `expired`：服务端未确认登录态有效，按恢复路线登录本轮用户给定账号。

## 2. 固定恢复路线：新建自己的页 → 判断是否登录 → 未登录直接登录 / 有任何登录先退出再登录 → 获取内存Cookie → 验证登录态

### 2.1 当前浏览器中新建自己的 Magpie 标签页

1. 仅使用 magpie-browser MCP 的 `browser`。先 `browsers`，多浏览器时用 `use_browser` 选定用户当前浏览器，之后不切换。
2. 无连接时提示用户打开原浏览器并启用 Magpie 扩展，等待用户完成；**不得自行新开浏览器实例或 profile**，不使用 chrome-devtools 或 browser-skill 的另开窗口路线。
3. **每次恢复开始一律 `tab_new` 新建自己的 Magpie 标签页**，URL 为 `https://tgc.tmall.com/ds/page/supplier/home`。记录返回 tab，后续操作显式传该 tab；同一次恢复后续判断、登录、换号与重试继续用这个自己新建的页，不是每步再开一个。
4. 不复用、不导航、不注入用户已有标签页、其他 agent 的 `~` 标签页、旧登录页或旧淘工厂页；不能先找一个已登录旧标签来获取会话。

### 2.2 先判断登录态，再按两种情况登录本轮账号

对自己新建的页 `snapshot`（**不对比已登录公司的名称或手机号**）：
- 仅按以下两种情况处理：
  1. **页面未登录（无公司登录）**：直接登录用户本轮给定账号；
  2. **页面存在任何登录信息/已登录（无论当前是什么公司或账号）**：必须在自己的页真实退出，再登录用户本轮给定账号。退出时**不要对账号栏使用 `hover`**（`hover` 仅弹出主账号信息 tooltip）；直接 `click` 账号栏（`"<公司名> 钉钉绑定管理"`）内的展开按钮打开菜单，再 `click` `"退出登录"`，等待跳回 `https://tgcwork.tmall.com/login` 后再填表登录。
- 若状态不明确，继续排查，不根据插件连接失败推断，也不可把模糊状态当作未登录。
- 若明确跳到登录页/显示登录表单，继续使用自己的页并打开 `https://tgcwork.tmall.com/login` 执行以下填表步骤。
- 页面加载异常、状态不明确或无法安全退出时，停止并排查。


填表步骤：
1. 用 snapshot 的 ref 定位 iframe 表单。当前工具要求本人登录时，请用户在官方表单选用本轮目标账号完成登录。获准代填时，先清空旧账号并输入本轮目标账号，再清空密码框（包括重新自动填充的内容）并输入本轮对应密码。仅检查字段是否有值和密码掩码长度，不读取或回显预填密码。
2. 填表用 `type` 按 ref，只用用户本轮提供的凭据。**对密码框（以及未聚焦的 iframe 输入框）执行 `type` 前先 `click` 该输入框 ref 聚焦**，输入后核对掩码长度。如果异常偏短，重新聚焦清空重输。两字段均有值且长度正常后，再使用真实登录按钮。无可用凭据时，请用户在表单完成登录一次并记录非敏感等待项。
3. 滑块、短信、验证码、二次验证都停下来让用户人工完成，绝不绕过。
4. 密码错误提示用户并索要正确密码，最多重试 2 次；账号不存在/停用/冻结/失效则停止，不盲重试。页面无错误且未跳转则再 snapshot 排查。
5. 登录后在**自己的同一标签页**进入 `https://tgc.tmall.com/ds/page/supplier/home`，继续获取Cookie。页面跳转不是最终成功。

### 2.3 官方 Playwright Extension 与内存复用

- Magpie 只做登录和真实页面交互；Python 使用官方扩展的 `context.cookies()` 获取含 HttpOnly 的 Cookie，再使用按域/路径/secure约束的 CookieJar 发送 HTTP，不向网页注入代理、不启动8899/8901桥。
- 扩展连接需要用户授权；若已配置私有扩展token则复用，不在聊天、日志或命令中展示。没有连接不等于没有登录，先解决扩展连接。
- 一次业务账号级流水线由 `SessionScope()` 创建仅监听回环地址的随机认证内存服务，登录态闸门和业务子进程继承连接引用，首次获取后复用同一服务快照，不为每个流程重复连接扩展。淘工厂和ERP独立缓存，ERP仅确有有效罚款订单才获取。
- 独立Python进程内也缓存；进程结束缓存销毁。独立执行完ensure_login后另起一个不共享scope的命令，仍须重新获取。跨退出/重启的永久复用不提供，不写Cookie文件。
- 缓存上限1800秒（或最早Cookie到期时间），过期/连接失败停止，不无限刷新；执行目标公司切换时，必须先结束旧scope并在真实页面退出，再登录目标账号，建立新scope重新获取并验证；禁止跨账号借用旧快照。
- 官方扩展会向现有浏览器打开连接标签；脚本先检查浏览器进程。获取Cookie后在断开MCP前自动清理当前连接页：每个MCP实例使用随机`memory-session-<nonce>`名称，仅处理当前 Playwright 上下文中唯一符合官方扩展`connect.html`、本实例名称、protocolVersion=2及本机回环relay路径的页面。取 Cookie 时在 MCP 进程内记录已验证的 Playwright Page 对象；若该对象之后直接变为`about:blank`，仍可清理。若已配置`PLAYWRIGHT_MCP_EXTENSION_TOKEN`自动连接，扩展会在初始化完成前把连接页原地转为唯一`about:blank`，此时若上下文仅有该唯一且未跳转他页的`about:blank`对象，也会在断开前一并关闭。未配置令牌自动连接时首次看到已经空白，或对象被替换、中途访问了其他页面、有多个匹配，保留不动。不关闭业务页或整个浏览器。关闭连接页可能使扩展立即断流，清理错误不覆盖已取得的内存Cookie。旧固定名称遗留页或无法证明归属的页不自动清理。若浏览器在检查后退出，存在官方实现的启动竞态，发现应停止，不承诺操作系统级绝不新进程。

### 2.4 服务端只验证登录态

```bash
python3 <skill目录>/scripts/ensure_login.py --wait 30
```

只由服务端确认 `loggedIn: true`（`check_session`），退出码 `0` 才可继续；**不对比**已登录公司的名称或手机号（`--expect-company` / `--expect-account` 为忽略的兼容参数）。页面显示、Cookie获取成功都不足以单独宣告成功。

验证码人工完成或换号后，用新scope重新获取Cookie并执行服务端登录态验证。持续no-session先排查扩展，不反复填表。业务结束只关闭自己创建的页面，用户标签不动。

## 3. 获取 token 与供其他 skill 引用

```bash
python3 <skill目录>/scripts/tmall_token.py
```

退出码同登录态闸门。CLI只输出hasXsrf等脱敏状态，不输出token或完整headers；`--with-headers`已拒绝。需要认证数据时用下面的Python import接口，仅在内存持有headers/session。退出码 `3` 回到固定恢复路线。

同一 Python 进程也可 import（这是调用接口，不是另一条登录恢复路线）：

```python
import sys
sys.path.insert(0, "<skill目录>/scripts")
import tmall_session
built = tmall_session.build_session()  # auto: Playwright + 内存复用
headers, session = built["headers"], built["session"]
ok = tmall_session.check_session(headers, session)
# 仅登录态有效（ok=True）才继续；不要调用fetch_company或查询公司名称/电话。headers/session仅在内存使用。
```

## 4. 账号切换

若本轮任务明确给定目标账号：新页明确未登录（无公司登录）则直接登录该账号；存在任何登录信息/已登录（无论当前公司为何）则先在自己的页真实退出，再登录该账号。**不得对比当前公司名称或手机号**。若目标账号凭据不可用，请用户在官方表单完成登录。切换账号后结束旧scope、建立新scope并重新验证服务端登录态（`loggedIn: true`）。验证码等人工验证仍按上文处理。若处于多公司资产盘算的首家公司启动：已按前述流程登录目标账号并通过公司pipeline内的服务端 `check_session` 门禁后，直接开始首家公司，不需要 `--record-logout`。仅 `planned_company_switch` 的后续换号交接，在确认未登录/退出旧会话后先执行原批次 `--resume --record-logout`取得 `switch_logout_verified`，再登录目标账号并以 `--resume` 继续。

## 安全红线

- 密码、cookie、XSRF token、完整请求头不写文件/状态/文档/普通日志/聊天回复，仅在表单和进程内存中使用。只展示 `accountHint`、`cookieCount`、`hasXsrf` 等脱敏状态。
- 不从浏览器保存密码、系统凭据或其他脚本提取密码；不得把含凭据的历史对话恢复到临时文件，事后删除也不允许。本轮用户提供的必要凭据可从会话上下文中的原始消息恢复到内存并用于本轮任务；不写入压缩摘要，摘要只保存原始消息的可恢复引用。确实无法安全取回时请用户在表单登录。验证码人工完成，不自动绕过。
- 不新开浏览器或 profile，不修改加密安全设置；所有浏览器操作只在自己新建的 Magpie 标签页，不复用用户或其他 agent 标签。
- 本skill负责按两种登录情形恢复目标账号并只验证服务端登录态（`loggedIn: true`），不对比已登录公司的名称或手机号。

## 适配器与恢复交接契约

- 本skill的 `scripts/playwright_session.py` 是会话适配器唯一实现；淘工厂导出同名模块仅为兼容入口，修复与回归集中在此处，不能再复制实现。
- 总盘算输出 `awaiting_agent` 时，当前agent按本skill立即恢复自己的页面，再原命令续跑；Python不操作Magpie或读取用户凭据。`awaiting_user` 仅用于真实缺输入/人工验证，不能从连接异常或退出码3直接推断。相同原因恢复一次仍失败，停止诊断，不反复提交表单。
- 连接页清理诊断只保存有界状态和类型；不保存页面URL、relay地址、nonce、Cookie或异常原文。清理失败/断流不覆盖已成功取得的Cookie；不能把无法证明关闭完成的断流报告成确定关闭。离线测试覆盖连接页仍在、取得后转为about:blank、跳转不相关页面、替换Page及多重匹配；不访问真实浏览器/网络。

## 依赖与脚本

Python 3.11+、Node/npm及已缓存的官方MCP；本地cookie兼容选项需要cryptography。Magpie仅在浏览器登录恢复时需要。

| 脚本 | 作用 |
|---|---|
| `scripts/ensure_login.py` | 登录态闸门与恢复提示，支持wait、兼容忽略参数、transport；旧bridge-url停用 |
| `scripts/tmall_token.py` | 仅输出脱敏状态；认证数据用import接口 |
| `scripts/tmall_session.py` | cookie解密、会话构建与服务端登录态验证；默认官方扩展 |
| `scripts/playwright_session.py` | 官方扩展适配、内存缓存与SessionScope |
旧桥源码仅保留历史兼容测试，禁止启动或注入。

### 同一执行期复用示例

```python
from playwright_session import SessionScope
with SessionScope():
    # 本进程build_session与继承环境的子进程共享Cookie快照；只验证登录态，不查询公司资料。
    run_company_pipeline()
```
