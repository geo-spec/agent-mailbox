FROM python:3.13-alpine
WORKDIR /app
COPY exchange exchange
COPY bin bin
RUN adduser -D -u 10001 app && mkdir /data && chown app /data
USER app
ENV AGENT_MAILBOX_HOME=/data
VOLUME /data
HEALTHCHECK --interval=30s --start-interval=1s --start-period=10s CMD wget -q -O - http://127.0.0.1:8797/health || exit 1
CMD ["python", "-B", "bin/exchange", "serve", "--host", "0.0.0.0"]
