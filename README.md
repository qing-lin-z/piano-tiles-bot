# 🎹 Piano Tiles Bot

多核并行钢琴块2自动点击器，基于 Win32 API 直调（BitBlt + SendInput），极低延迟。

## 特性

- 🚀 **Win32 原生**：BitBlt 截屏 + SendInput 点击，无 Python 中间层
- 🧵 **多核并行**：每列独立线程 + CPU 亲和性绑定，列间零干扰
- 🎯 **纯单击模式**：所有方块统一单击，简洁高效
- 🖥️ **实时预览**：tkinter 界面，可视化检测线、列分割
- ⌨️ **全局热键**：F1/F2 标定，F3 启停，无需管理员权限
- 🎚️ **零依赖**：仅需 Python 3 + numpy + Pillow，无需 mss/pynput/opencv

## 架构

```
Core 0: GUI 主线程
Core 1: 截图线程 (BitBlt 持续截屏)
         ↓ SharedFrame 共享缓冲区
Core 2+ : 列 Worker × N (每列独立检测 + 点击)
```

## 快速开始

```bash
git clone https://github.com/qing-lin-z/piano-tiles-bot.git
cd piano-tiles-bot
pip install numpy Pillow
python bot.py
```

## 使用说明

1. 启动程序，打开钢琴块2游戏
2. 用 **F1** 标定游戏区域左上角（鼠标放在游戏左上角按 F1）
3. 用 **F2** 标定游戏区域右下角
4. 调节右侧参数（列数、检测线高度、暗度阈值）
5. 按 **F3** 开始/停止自动点击

## 参数说明

| 参数 | 范围 | 默认值 | 说明 |
|------|------|--------|------|
| 列数 | 1-8 | 4 | 游戏列数，标准为4列 |
| 检测线(%) | 50-98 | 88 | 检测线在游戏区域中的位置 |
| 暗度阈值 | 30-150 | 80 | 判断黑块的灰度阈值，越低越严格 |

## 注意事项

- 仅供学习研究 Win32 API、多线程并行编程使用
- 请勿用于破坏游戏公平性

## License

MIT
