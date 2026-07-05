# Design System

## Direction

Notion 式产品工具：安静、清晰、密度适中。鸭子角色承担趣味和识别度，其余界面保持克制。

## Color

- Background: cool tinted neutral `#eef1ef`
- Surface: white `#ffffff`
- Ink: deep green-black `#16211f`
- Muted: tinted gray `#66716e`
- Primary action: deep green `#163f39`
- Selection accent: warm coral `#d96b47`
- Success/selected tint: pale green `#eaf5f2`

## Typography

使用 `Avenir Next`、`PingFang SC`、`Microsoft YaHei` 的单一无衬线体系。标题 16-18px，正文 12-14px，依靠字重与间距建立层次，不使用夸张字号。

## Components

- 面板圆角 8px，使用轻边框或短阴影，不同时堆叠重效果。
- 主按钮使用深绿色，次要操作保持白底细边框。
- 角色卡为三列单选，选中态使用暖珊瑚色完整边框。
- 小类为多选标签，使用绿色选中态，至少保留一个。
- 上传区使用虚线边框与清晰空状态，拖入时提供明确反馈。

## Motion

状态切换控制在 150-200ms，使用自然 ease-out。动效只表达选择、加载与定位，并为 `prefers-reduced-motion` 提供关闭方案。
