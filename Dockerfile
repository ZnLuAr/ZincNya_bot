# ZincNya Bot 的生产镜像（Linux 形态）。构建与运行方式见 README「用容器跑」一节。
FROM python:3.11-slim

# 运行期依赖的系统库：
#   libmagic1  python-magic 识别文件类型（表情包格式检测）
#   ffmpeg     表情包转 GIF；代码先看项目 ffmpeg/ 目录，再看 PATH（utils/stickerDownloader.py）
#   7zip       大文件分卷——py7zr 0.22.0 不支持分卷，archiver 固定回退到 7z 命令行
#   tzdata     让 TZ 环境变量决定日志时间戳
RUN apt-get update \
 && apt-get install -y --no-install-recommends libmagic1 ffmpeg 7zip tzdata \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 依赖层放在代码层之前：requirements/ 没变时不重新装依赖
COPY requirements/ requirements/
RUN pip install -r requirements/all.txt

COPY . .

# memory 语义检索的 ONNX 模型（约 95MB）烘进镜像：模型按 modelManifest.json 的 sha256
# 钉死，和代码一起换版本；放卷里的话，升级镜像后旧模型校验失败，检索退回纯词法（记一条
# WARNING、每 30 秒重试）。
# 下载与校验走 scripts/llmMemory/memoryModel.py，不在这里另写一份。config.py 导入时
# 要求 BOT_TOKEN，构建期给个占位值。HF_ENDPOINT 给连不上 huggingface.co 的构建机换镜像站。
# /model-cache 是 BuildKit 缓存挂载：代码变了触发重建时直接复用已校验的模型，不再下载。
ARG HF_ENDPOINT=https://huggingface.co
RUN --mount=type=cache,target=/model-cache \
    BOT_TOKEN=build-time-placeholder \
    python scripts/llmMemory/memoryModel.py install --model-dir /model-cache/model --endpoint "$HF_ENDPOINT" \
 && mkdir -p .cache/llmMemory \
 && cp -a /model-cache/model .cache/llmMemory/model

# 以非 root 运行。UID/GID 固定 1000，和 Debian 上第一个普通用户一致，绑定挂载进来的
# data/ log/ 不用改属主；宿主 UID 不是 1000 时在 compose.yml 里用 user: 覆盖。
# download/ 是表情包下载的落盘目录，不在挂载列表里，每次重建容器清空；user: 换成别的 UID 后
# 它的属主还是 1000，所以放宽成谁都能写。.cache/ 里的模型运行期只读，保持 root 属主。
# data/ 连内容一起改属主：随仓库进镜像的 afcToolsBuiltin.json 在初始化 / 迁移时会被写回。
RUN groupadd --gid 1000 zincnya \
 && useradd --uid 1000 --gid zincnya --create-home zincnya \
 && mkdir -p data log download \
 && chown -R zincnya:zincnya data log download \
 && chmod a+rwX download

USER zincnya

CMD ["python", "bot.py"]
