#!/bin/sh
# 容器入口：把 SQLite 数据库放到 Docker 命名卷，而不是 VirtioFS 共享挂载。
#
# 原因：macOS Docker Desktop 的共享目录不支持 SQLite WAL 所需的共享内存映射，
# app.db-wal / app.db-shm 会被异常 unlink，之后读库直接报
# "sqlite3.OperationalError: disk I/O error"，页面 500。
# 附件、临时文件仍然落在宿主 data/（普通文件读写没问题），只有库文件搬到
# VM 内 ext4 的文件系统上（/app/dbdata，命名卷）。
set -e

VOL_DIR=/app/dbdata
DB_LINK=/app/data/app.db

mkdir -p "$VOL_DIR"

if [ -f "$DB_LINK" ] && [ ! -L "$DB_LINK" ]; then
    # 首次升级：把宿主上的旧库搬进命名卷，旧文件改名留档，不删除
    if [ -f "$VOL_DIR/app.db" ]; then
        TS=$(date +%Y%m%d-%H%M%S)
        echo "[entrypoint] 命名卷已有库，宿主旧库改名为 app.db.legacy-$TS"
        mv "$DB_LINK" "/app/data/app.db.legacy-$TS"
    else
        echo "[entrypoint] 迁移宿主旧库到命名卷 $VOL_DIR/app.db"
        rm -f "$DB_LINK-wal" "$DB_LINK-shm"
        cp "$DB_LINK" "$VOL_DIR/app.db"
        TS=$(date +%Y%m%d-%H%M%S)
        mv "$DB_LINK" "/app/data/app.db.legacy-$TS"
    fi
fi

ln -sfn "$VOL_DIR/app.db" "$DB_LINK"
echo "[entrypoint] 数据库路径：$DB_LINK -> $(readlink -f "$DB_LINK")"

exec "$@"
