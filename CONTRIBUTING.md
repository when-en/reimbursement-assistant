# 参与改进报销助手

欢迎提交问题、界面改进建议和代码贡献。在 [Issues](https://github.com/when-en/reimbursement-assistant/issues) 搜索是否已有相关讨论，再描述你遇到的情况。发票识别问题优先使用合成样本，保留出错字段的版式和必要金额关系即可。请将真实发票、二维码、单位税号、个人资料、账号、工作数据库和正式报销材料保存在本地。

## 在 Windows 上开发

Fork 本仓库，克隆你自己的副本，然后为改动新建分支。从项目根目录运行以下命令。试用目录使用临时路径，可用于合成数据验收。

```powershell
py -3.10 -m venv .venv-desktop
.\.venv-desktop\Scripts\python.exe -m pip install -r requirements-desktop.txt
.\.venv-desktop\Scripts\python.exe -m app --data-dir (Join-Path $env:TEMP '报销助手贡献测试')
.\.venv-desktop\Scripts\python.exe -m unittest discover -s tests -q
.\.venv-desktop\Scripts\python.exe reimbursement_automation.py --self-test
```

## 提交 Pull Request

- 在说明中写明改动解决的问题、操作步骤和实际验证结果。
- 改动识别规则时，提供合成回归用例和期望字段。改动金额、查重或付款规则时，说明采用的业务约定。
- 改动界面时，可以附用合成数据截取的前后截图。每个 Pull Request 处理一项相关改动。
- 提交前用 `git status --short` 和 `git diff --cached` 检查暂存文件及改动。

项目源码采用 [MIT 许可证](LICENSE)。第三方依赖与随包附带的许可文本适用各自的许可证。

## 版本与发布

正式版本使用「主版本.功能版本.修复版本」。例如 `1.0.1` 适用于兼容性修复，`1.1.0` 适用于向后兼容的新增功能，`2.0.0` 用于不兼容的接口或数据格式变化。编号从首个公开安装版 `1.0.0` 起算。

发布时更新 `app/__init__.py` 中的版本号和 [更新日志](CHANGELOG.md)，运行测试并构建 Windows 软件，将对应提交标记为 `v<版本号>`。每个标签对应一个独立的 GitHub Release，附安装包、免安装版和 `SHA256.txt`。发布后的文件和标签按原版本保留，修订通过后续版本交付。

报销助手的正式 Release 统一在本仓库发布。拥有写入权限的维护者可以打标签并发布版本。其他贡献者可通过 Pull Request 提交改动，合并后纳入同一项目的后续版本。
