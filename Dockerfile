FROM python:3.12-alpine

LABEL maintainer="IPTV-Hub"
LABEL description="Self-hosted IPTV aggregator, real-stream deep prober, dual-stack router & Migu VIP console"

# 切换阿里云 Alpine 软件源加速国内云服务器构建，并安装 ffmpeg 与时区支持
RUN sed -i 's/dl-cdn.alpinelinux.org/mirrors.aliyun.com/g' /etc/apk/repositories \
    && apk add --no-cache ffmpeg tzdata ca-certificates \
    && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone

WORKDIR /app

COPY app ./app
COPY run.py requirements.txt ./

RUN mkdir -p /app/data /app/output

ENV PYTHONUNBUFFERED=1
ENV IPTV_HOST=0.0.0.0
ENV IPTV_PORT=16888

EXPOSE 16888

VOLUME ["/app/data", "/app/output"]

# 自动读取环境变量 IPTV_PORT 与 IPTV_HOST，无需硬编码端口
CMD ["python3", "run.py"]
