#!/data/data/com.termux/files/usr/bin/sh
# Termux:Boot 开机自启脚本
# 安装: 先安装 Termux:Boot 应用并打开一次，然后执行
#   mkdir -p ~/.termux/boot && cp scripts/termux-boot-kgw.sh ~/.termux/boot/ && chmod +x ~/.termux/boot/termux-boot-kgw.sh
termux-wake-lock
exec "$HOME/kimi_coding_gateway/kgw" start
