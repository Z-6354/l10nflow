# {{ project.name }} 汉化说明

本仓库是 {{ project.name }} 的中文本地化发行版。
由本地化发行与更新系统维护，非上游官方发行。

## 项目与版本
- 官方项目：[{{ project.name }}]({{ upstream.url }})
- 汉化仓库：{{ localization.repo_url }}
- 上游版本：{{ source.version_or_commit }}
- 汉化发行版本：{{ release.version }}
- 目标语言：{{ locale.display_name }}

## 下载与使用
{{#each downloads.available}}
- {{ label }}：{{ url }}
{{/each}}
{{#unless downloads.available}}
当前暂无可用公开下载，请查看项目发布状态。
{{/unless}}

## 汉化范围与文件修改
{{#each changes}}
- `{{ path }}`：{{ kind }}；{{ summary }}
{{/each}}
仅列本轮真实修改；不将未验证内容称为完成。

## 后续更新
使用本项目发行版配置的更新渠道。
兼容的译文可单独更新；程序变化按平台更新。

## 反馈与许可
{{#if feedback.url}}反馈入口：{{ feedback.url }}{{/if}}
保留上游许可证与版权声明，具体见原许可文件。

说明模板：{{ template.id }}@{{ template.version }}
