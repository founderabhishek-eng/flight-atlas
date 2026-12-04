FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY flight_atlas ./flight_atlas
RUN pip install --no-cache-dir .
ENV FLIGHT_ATLAS_DATA=/data HOST=0.0.0.0 PORT=8000
VOLUME /data
EXPOSE 8000
CMD ["flight-atlas", "serve"]
