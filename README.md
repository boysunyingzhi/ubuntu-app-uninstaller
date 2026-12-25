# Ubuntu 软件卸载器

一款面向 Ubuntu 桌面的中文 GTK 3 工具。可以按应用名或包名查找软件，在同一窗口核对安装来源、预览批量卸载、检查更新和查找卸载残留。

**Ubuntu App Uninstaller** is an independent, Chinese-language desktop utility for inspecting, updating and removing applications on Ubuntu.

![软件清单与来源判断，使用虚构的演示数据](assets/preview.png)

*截图使用演示数据。应用名称、版本、数量和磁盘用量均为示例。*

## 快速开始

在 Ubuntu 图形桌面中下载并解压本仓库，打开项目目录。需要 Python 3.8 或更高版本、GTK 3 和 PyGObject。建议使用系统 Python，以便加载 Ubuntu 提供的 GTK 和 APT 模块。

如果缺少依赖，可先安装以下软件包。已有中文字体时可以省略 `fonts-noto-cjk`。

```sh
sudo apt install python3-gi python3-gi-cairo python3-cairo python3-apt \
  gir1.2-gtk-3.0 gir1.2-gdkpixbuf-2.0 librsvg2-common fonts-noto-cjk
```

先直接运行，查看应用列表。

```sh
/usr/bin/python3 ubuntu_app_uninstaller.py
```

如需在“显示应用程序”中添加入口，使用当前桌面账号执行以下命令。

```sh
/usr/bin/python3 install.py
```

安装后在应用菜单搜索 **Ubuntu 软件卸载器**。从新版项目目录再次运行安装脚本即可更新工具。程序安装到 `~/.local/bin`，菜单项和图标放在 `$XDG_DATA_HOME` 下，默认使用 `~/.local/share`。安装脚本会检查已存在的文件，遇到无法确认的同名文件会停止。

要移除本工具，在项目目录运行以下命令。卸载器只移除自身的程序、图标、菜单项和安装记录，保留用户数据及卸载历史。

```sh
/usr/bin/python3 install.py --uninstall
```

## 支持范围

| 软件来源 | 如何识别 | 可以做什么 |
| --- | --- | --- |
| APT 和本地 DEB | dpkg 登记的包与桌面入口 | 单项或批量卸载、检查依赖、有可信更新源时更新 |
| Snap | snapd 登记的可见桌面应用 | 核对修订号、卸载或更新应用 |
| AppImage | 常见用户目录第一层的可执行 AppImage | 查看文件位置，部分应用可更新 |
| 本地入口 | 独立启动器和 `~/.local/bin` 中的命令 | 只读查看路径，打开所在目录 |

**用户安装** 结合初装清单、APT 和 dpkg 历史、桌面入口及安装标记推断。证据不足时显示 **来源待确认**。找不到某个包时，按 **Ctrl+F** 跨分类搜索，或从 **DEB 软件包** 查看。**Esc** 清除搜索，**F5** 刷新清单。未登记的独立程序、没有桌面入口的 Snap 和完整的 Flatpak 清单不在覆盖范围内。

## 使用时请留意

- **批量卸载** 支持跨页勾选。预览会列出 APT 计划和连带移除项。默认保留系统配置。选中“同时清除 DEB 系统配置”会影响这次移除涉及的 DEB 包。系统必需包、锁定包、异常安装及识别出的 Codex 和 ChatGPT 条目受保护。预装和自动安装的包无法直接批量勾选。
- **软件更新** 默认读取本机 APT 索引，点击“联网检查”才刷新所选来源。先核对版本、下载量和依赖，再确认。遇到其他未配置的包时，会检查能否单独更新所选 DEB。独立方案需要足够的可用内存，且不会修复已有依赖错误。
- **配置与下载** 保留用户数据和已修改的 DEB 配置。应用升级时仍可能迁移自己的设置。常规 APT 更新成功后清理本次新下载的包，失败时可能留有部分缓存。Snap 的回退版本由系统管理。AppImage 更新需要系统管理的 `appimageupdatetool`，目前只支持部分带 GitHub Releases 更新信息的 64 位 Type 2 文件，确认信任发布仓库后再替换原文件。
- **残留扫描** 默认不勾选任何文件。只有明确匹配已卸载软件的专属缓存和少量配置可移至回收站。个人数据、共享目录、系统配置和无法确认归属的文件只供查看。清空回收站前可从文件管理器恢复。

## 权限和隐私

用普通用户运行程序。刷新 APT 索引、更新或卸载系统软件时，工具通过 `pkexec` 请求授权。若出现 `NoNewPrivs=1`，请关闭受限窗口，从 Ubuntu 应用菜单重新启动。在确认前检查完整清单，尤其是连带移除项。操作中途失败时，已经完成的部分不会自动回滚。

软件清单和安装来源判断使用本机记录。联网检查和下载可能访问已配置的软件源、Snap 商店及支持的 AppImage 发布源。成功卸载后，程序会在 `$XDG_DATA_HOME/ubuntu-app-uninstaller/removed.json` 保存最近最多 600 项的来源、包名、显示名称和桌面标识，用于后续扫描。报告问题时请先遮盖用户名、个人路径和私有软件源地址。

已在 Ubuntu 20.04、GTK 3.24 和系统 Python 3.8 环境核对主界面及预览。其他系统版本的包管理器输出可能不同，无法核对的操作会停止。请在隔离的测试环境中验证真实卸载和更新。

## 许可证

本项目采用 [GNU General Public License v3.0](LICENSE)（`GPL-3.0-only`）。这是独立社区项目，与 Ubuntu 官方无隶属关系。
