FROM python:3.12-slim-bookworm

LABEL maintainer="legal-doc-reviewer"
LABEL description="局域网法律文档智能分析系统（脱敏后交 LLM 三阶段分析）"

WORKDIR /app

# 镜像源可通过 --build-arg 覆盖（默认国内清华源，外网部署可换官方源）
ARG APT_MIRROR=mirrors.tuna.tsinghua.edu.cn
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

# 系统依赖：
#   tzdata                 时区
#   libreoffice-writer-nogui  仅 .doc（老式 Word）需要，提供 soffice；
#                             无 GUI 变体 + --no-install-recommends 可省掉 Java/字体等推荐包。
#                             缺失时应用按设计降级（该附件 failed，其余文件照常处理）。
#   fonts-noto-cjk         .doc → .docx 转换时的中文字体回退，避免中文排版信息丢失
RUN sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources 2>/dev/null || \
    sed -i "s|deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list 2>/dev/null; \
    apt-get update && \
    apt-get install -y --no-install-recommends \
        tzdata \
        libreoffice-writer-nogui \
        fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LDR_DATA_DIR=/app/data

RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# Python 依赖（版本锁定见 requirements.txt；不装 -e .，容器内代码直接来自 COPY）
COPY requirements.txt ./
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r requirements.txt

# 应用代码
COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/
COPY scripts/ ./scripts/
COPY run.py pyproject.toml ./

# 数据目录（数据库 / 附件 / 加密密钥 / 后台口令）
# 注意：容器以 root 运行。macOS Docker Desktop 的 VirtioFS 绑定挂载把宿主目录映射为
# 固定 UID，镜像内自建的非 root 用户（如 uid 10001）对该挂载点没有写权限（连 root 在
# 宿主侧 chown 后也会被拒绝），只有默认的 root 在容器内可写；而 Docker Desktop 会把容器
# root 写出的文件映射回宿主当前用户（fuqiang），所以宿主侧不会出现 root 属主文件。
RUN mkdir -p /app/data/attachments /app/data/temp /app/dbdata

EXPOSE 8030

# 健康检查：/health 会探测 10 个必需依赖并返回 status=ok|degraded，
# 依赖齐全时退出码 0；degraded 由应用页面提示，不因此重启容器。
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8030/health', timeout=8)" || exit 1

# 直接用 uvicorn 启动（不用 `run.py run`：那会先尝试 pip 安装依赖，容器内不需要且需联网）
# 入口脚本先把 app.db 指向命名卷 /app/dbdata（VirtioFS 上放 WAL 库会 disk I/O error）
ENTRYPOINT ["/bin/sh", "/app/scripts/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8030", "--proxy-headers"]
