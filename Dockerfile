FROM python:3.12-alpine

LABEL maintainer="IPTV-Hub"
LABEL description="Self-hosted IPTV aggregator, real-stream deep prober, dual-stack router & Web console"

# 安装 ffmpeg (提供 ffprobe 以增强 RTSP/RTP/特殊编码流探测) 与时区支持
RUN apk add --no-cache ffmpeg tzdata ca-certificates \
    && cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && echo "Asia/Shanghai" > /etc/timezone

WORKDIR /app

COPY app ./app
COPY run.py requirements.txt ./

RUN mkdir -p /app/data /app/output

ENV PYTHONUNBUFFERED=1
ENV IPTV_HOST=0.0.0.0
ENV IPTV_PORT=8765

EXPOSE 8765

VOLUME ["/app/data", "/app/output"]

CMD ["python3", "run.py", "--host", "0.0.0.0", "--port", "8765"]
