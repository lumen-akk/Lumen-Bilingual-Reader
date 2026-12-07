# 第三方来源与许可说明

Lumen Bilingual Reader（Lumen 双语文献阅读器）的源码、词库与运行依赖有不同的授权范围。本文件用于说明本次源码发布包含什么，以及哪些事项仍需在其他分发形式中单独核对；它不是整包已经完成全部许可审计的结论。

## 自有源码

本项目作者拥有权利的自有源码按根目录 [LICENSE](LICENSE) 中的 MIT 许可证提供，Copyright © 2026 Lumen（路明）。这项授权不覆盖下面列出的词库数据，也不改变第三方库、解释器、系统组件或用户文献的许可证。

MIT 对自有代码的授权，与整合第三方组件后产品的分发条件是不同事项。不要据此将包含所有依赖的应用标记为“全部 MIT”或“不受其他许可约束”。

## 随附词库：CC-CEDICT 派生数据

本源码包包含 `lexical/terms.sqlite3`，用于在本地已打开的中英文页面中查找对应词语。该数据库不是本项目作者独立编写的完整词典。

- 原数据：CC-CEDICT 社区维护的中英词典，由 MDBG 发布，包含来自 CEDICT 的材料；CEDICT 原始署名为 Copyright © 1997, 1998 Paul Andrew Denisowski。
- 来源：[MDBG CC-CEDICT](https://www.mdbg.net/chinese/dictionary?page=cc-cedict)。
- 原包记录的下载地址：[cedict_1_0_ts_utf-8_mdbg.zip](https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.zip)。
- 原包记录的源文件：`cedict_ts.u8`，发布时间为 `2026-11-19 02:40:02 UTC`，原有 125,446 条记录。这是随附来源说明中的记录，不表示本次发布重新下载并验证了该历史版本。
- 已声明的改造：选取简体、繁体词目和短英文释义，省略读音、使用说明与较长释义，统一部分英文拼写形式，并建立可双向检索的 SQLite 索引。
- 许可：数据库按 [Creative Commons Attribution-ShareAlike 4.0 International（CC BY-SA 4.0）](https://creativecommons.org/licenses/by-sa/4.0/legalcode) 提供。

原有 [lexical/NOTICE.txt](lexical/NOTICE.txt) 随数据库完整保留。分享或改编数据库时，应保留适当署名、许可链接和修改说明，并遵守相同方式共享等适用条件。根 MIT 不取代这份数据许可。CC-CEDICT 贡献者、MDBG 和原作者与本项目没有隶属关系，也未因此为本项目背书。

本次没有附带原始词典文件或数据生成脚本；现有来源记录不足以单独证明该历史输入与索引之间的全部重建过程。

## 运行依赖

本仓库不捆绑下面列出的第三方包。用户通过 [requirements.txt](requirements.txt) 安装运行依赖；该清单决定本次直接依赖的版本。下表记录从原便携包元数据核对到的组件和许可，用于说明来源，不表示完整覆盖所有传递依赖与二进制内嵌组件。

| 组件 | 原包所见版本 | 原包声明的许可 / 来源 |
| --- | --- | --- |
| PyMuPDF / MuPDF | 1.28.2 | GNU AGPL 3.0 或 Artifex 商业许可；[PyMuPDF 项目](https://github.com/pymupdf/PyMuPDF)、[Artifex licensing](https://artifex.com/licensing) |
| python-docx | 1.2.0 | MIT；[项目](https://github.com/python-openxml/python-docx) |
| lxml | 6.1.3 | 主体 BSD 3-Clause，另有第三方例外及二进制依赖；[项目](https://lxml.de/) |
| typing_extensions | 4.16.0 | PSF-2.0；[项目](https://github.com/python/typing_extensions) |

Python / Tcl / Tk 由用户安装的 Python 环境提供。可选 LibreOffice、Windows 文档筛选器以及其他系统组件由各自提供者授权，本项目不包含或自动安装它们。

### PyMuPDF / MuPDF 的分发边界

阅读器直接调用 PyMuPDF 完成 PDF 读取、渲染和部分 Word 预览处理。PyMuPDF 的开源许可与商业许可是不同授权路径；本次没有取得或随包附带商业授权证明。

在开源路径下，应按适用的 [AGPLv3](https://www.gnu.org/licenses/agpl-3.0.html) 核对组合使用、修改和分发要求；这些要求不只涉及网络服务。仅把库交给用户自行安装，也不能据此断言整合后的产品不再受相关许可条件约束。

若再发布包含 PyMuPDF / MuPDF 二进制的便携版，应落实适用的完整许可证、版权与修改声明、对应源码范围、构建材料和源码提供方式；仅给出上游项目首页或附带几个 Python 文件、头文件，不足以证明已完成对应源码要求。也可以另行取得确实覆盖所需用途和再分发方式的 Artifex 商业许可。

原便携环境中 PyMuPDF 的 `COPYING` 仅含一行双许可声明。构建记录给出了 PyMuPDF commit `12786d12b2962a1d77fd13b103162eddf749644c`，以及 MuPDF 1.28.2 的上游源码归档地址；这些是进一步核查的线索，本次未联网验证它们与原二进制的对应关系。

### lxml 二进制组件

原包所带 lxml 的 `LICENSES.txt` 说明官方二进制轮子还可能包含 zlib、iconv、libxml2、libxslt 和 libexslt，其中 iconv 标为 LGPL 2.1。若分发具体 wheel 或包含它的 runtime，应根据实际构建与链接方式核对相应许可、源码及替换 / 重新链接要求，不能只以 lxml 主体 BSD 许可证概括全部组件。

## 本次没有发布便携运行环境

本源码发布不包含原包的 `runtime/`。原运行环境含有面向特定开发环境定制的 SSL / CA 配置，不能直接作为通用、干净的 Python 运行时分发；本项目也未把它作为便携版 Release 提供。

原运行环境还包含 Python、Tcl/Tk、OpenSSL、libffi、SQLite、Microsoft VC runtime 以及各依赖的二进制。其精确版本、版权声明、再分发条件与必要源码材料需要在制作便携版时逐项核对。源码仓库中的 MIT 许可证不为这些组件提供替代授权。

## 用户文献与外部翻译

本项目不附带用户论文、译文、私人目录数据库或 `.alignment.json` 实例。用户提供的材料继续遵循其自身的授权。阅读器读取已有文档和映射；外部翻译、OCR 或配套技能不因 README 中的提及而成为本项目捆绑的软件或服务。

本说明基于发布准备时对本地原包的静态核对。依赖安装和运行验证的实际范围见 [VALIDATION.md](VALIDATION.md)；未验证事项不应被解释为已完成许可或兼容性证明。
