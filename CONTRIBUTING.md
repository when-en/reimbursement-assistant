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
