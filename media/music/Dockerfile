# walkman.py and its tools: Python and ffmpeg (with LAME) on Alpine.
FROM alpine:3.22
RUN apk add --no-cache python3 ffmpeg
COPY walkman.py /usr/local/bin/walkman
RUN chmod 755 /usr/local/bin/walkman
ENTRYPOINT ["/usr/local/bin/walkman"]
