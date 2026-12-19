# 百度贴吧批量自动签到

零依赖的 Python 单文件程序，自动给你关注的所有吧签到。

用法和常见贴吧签到脚本一样：只需要提供一个 `BDUSS`。接口用的是当前可用的版本（与仍在维护的开源库 aiotieba 4.9.0 一致）。

## 功能

- 自动获取你关注的全部吧，先「一键签到」，再复查并对漏签的吧逐个补签
- 每次运行输出汇总，并写入日志文件 `tieba_sign.log`
- 一条命令注册 Windows 计划任务，每天自动运行
- 也能放进 GitHub Actions 运行（读取环境变量 `BDUSS`）

## 使用步骤

### 1. 获取 BDUSS

1. 用浏览器登录 <https://tieba.baidu.com>
2. 按 `F12` 打开开发者工具，切到「应用程序」（Application）→ 左侧「Cookie」→ `https://tieba.baidu.com`
3. 找到名为 `BDUSS` 的一行，复制它的值（一般是 192 个字符）

BDUSS 等于你的登录凭证，不要发给别人，也不要提交到仓库。

### 2. 首次运行：保存 BDUSS 并签到一次

在本文件夹打开命令行，执行：

```
python tieba_sign.py --save-bduss <BDUSS>
```

`<BDUSS>` 换成上一步复制的内容。它会被保存到同目录的 `config.json`，以后运行不用再填。

正常情况下会看到：

```
登录成功：你的用户名（uid 1234567）
共关注 37 个吧，今日已签 0 个，待签 37 个
一键签到：成功
签到结束：已签 37/37（本次新签 37，之前已签 0，失败 0，不可用 0），用时 2.1 秒
```

### 3. 设定每天自动运行

双击 `安装定时任务.bat`，或者执行：

```
python tieba_sign.py --install-task 08:00
```

时间可以改成你电脑通常开着的时刻。之后每天到点会静默运行，结果写进 `tieba_sign.log`。

- 换时间：重新执行 `--install-task 新时间`
- 取消：`python tieba_sign.py --remove-task`
- 查看或手动触发：打开「任务计划程序」，找名为 `TiebaSign` 的任务

## 参数

| 参数 | 说明 |
| --- | --- |
| `--bduss <BDUSS>` | 本次运行使用的 BDUSS，不保存 |
| `--save-bduss <BDUSS>` | 保存到配置文件，以后不用再填 |
| `--list` | 只列出关注的吧和今日签到状态，不签到 |
| `--no-msign` | 跳过一键签到，直接逐个签到 |
| `--only-msign` | 只做一键签到，不逐个补签 |
| `--delay <秒>` | 逐个签到时每个吧之间的间隔，默认 1 秒 |
| `-v` | 在屏幕上也显示每个吧的签到明细 |
| `--install-task [HH:MM]` | 注册每天定时运行的计划任务，默认 08:00 |
| `--remove-task` | 删除计划任务 |

BDUSS 的读取顺序：`--bduss` 参数 → 环境变量 `TIEBA_BDUSS` / `BDUSS` → `config.json` 里的 `bduss` 字段。

退出码：`0` 正常（已封禁等不可用的吧单独统计，不算失败），`1` 有吧没签上，`2` BDUSS 缺失或已失效。

## 放到 GitHub Actions 上运行（电脑不用开机）

全程在浏览器里完成，不需要安装 git。先确认浏览器能打开 <https://github.com> 并已登录。

### 1. 新建仓库

1. 点右上角「+」→ **New repository**
2. Repository name 随便填，例如 `tieba-sign`
3. 选 **Private**（私有）。公开仓库 60 天没有活动，GitHub 会自动停掉定时任务
4. 其它不动，点 **Create repository**

### 2. 上传脚本

1. 在新建完的页面上点 **uploading an existing file**
2. 把本文件夹里的 `tieba_sign.py` 拖进去，或点 **choose your files** 选择它
3. 点 **Commit changes**

不要上传 `config.json`，里面存着你的 BDUSS。

### 3. 添加定时配置

1. 回到仓库首页，点 **Add file** → **Create new file**
2. 在文件名框里输入 `.github/workflows/tieba_sign.yml`（输入 `/` 时会自动建立文件夹）
3. 把下面内容原样粘贴到正文，然后点 **Commit changes**

```yaml
name: 贴吧自动签到

on:
  schedule:
    - cron: "30 22 * * *" # UTC 22:30 = 北京时间 06:30
  workflow_dispatch:

jobs:
  sign:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: 签到
        run: python tieba_sign.py
        env:
          BDUSS: ${{ secrets.BDUSS }}
```

本文件夹里已经有这个文件（`.github/workflows/tieba_sign.yml`），在第 2 步时把 `.github` 文件夹整个拖进去也可以。

### 4. 保存 BDUSS

1. 在仓库页面点 **Settings** → 左侧 **Secrets and variables** → **Actions**
2. 点 **New repository secret**
3. Name 填 `BDUSS`（全大写，一字不差），Secret 填 BDUSS 的值
4. 点 **Add secret**

### 5. 手动跑一次

1. 点 **Actions** 标签页，左侧点「贴吧自动签到」
2. 右侧点 **Run workflow**，再点绿色的 **Run workflow**
3. 稍等几秒刷新页面，点最新的那一行，再点 **签到**，展开「签到」步骤
4. 看到「签到结束：已签 N/N」就成功了

之后每天北京时间 06:30 自动运行，GitHub 繁忙时可能晚几分钟。运行失败时那一行会显示红叉，GitHub 还会给你的注册邮箱发一封失败通知邮件，例如 BDUSS 过期的时候。更新 BDUSS：Settings → Secrets and variables → Actions，点 `BDUSS` 右侧的铅笔图标。

BDUSS 会加密保存在 GitHub 的服务器上，日志里不会显示。如果不想把它交给 GitHub，就用前面的本地计划任务。

## 常见问题

**提示「登录失败，BDUSS 可能已失效」**
BDUSS 过期了。重新登录贴吧，按第 1 步再取一次，用 `--save-bduss` 更新。

**提示「没签上的吧」**
多半是该吧触发了验证码或风控。稍后重新运行一次即可，已经签过的吧会自动跳过。连续 5 个吧失败时程序会停手，避免继续请求。

**提示某些吧「不可用」（error_code=340006）**
这些吧已封禁或目录异常，在手机上同样签不了。程序会把它们单独统计为「不可用」，不算签到失败，也不会因此停手。

**关注的吧超过 200 个**
接口单次最多返回 200 个吧，多出的部分不会处理，程序会给出提醒。

**到点没有运行**
计划任务在当前用户登录状态下执行，电脑需要开机并登录。错过的那一次会在下次开机后尽快补跑。

**签到经验是多少**
程序调用的是 App「一键签到」和「签到」使用的接口，经验按贴吧的规则计算，程序本身不决定。

## 注意

- 用的是非官方接口，贴吧随时可能调整，届时需要更新程序
- 自动签到属于第三方自动化操作，不符合贴吧用户协议，存在账号被限制的可能，请自行权衡
