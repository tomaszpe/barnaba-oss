FROM python:3.12-slim-bookworm
ARG ACCEPT_MMS_NONCOMMERCIAL=false
RUN test "$ACCEPT_MMS_NONCOMMERCIAL" = true || (echo 'Read mms/NOTICE.md before enabling the optional voice.' >&2; exit 1)
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir torch==2.9.1 --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir transformers==4.57.5 uroman==1.3.1.1 numpy==1.26.4 safetensors==0.7.0 huggingface-hub==0.36.0
RUN python -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='facebook/mms-tts-tir', revision='cd216946d4d313dc9083f492d9e7dba151dbd90e', local_dir='/opt/model', allow_patterns=['config.json','model.safetensors','special_tokens_map.json','tokenizer_config.json','vocab.json'])"
COPY NOTICE.md /opt/NOTICE.md
COPY mms_service.py /opt/mms_service.py
ENV HF_HUB_OFFLINE=1 TOKENIZERS_PARALLELISM=false PYTHONUNBUFFERED=1 MMS_THREADS=1 MMS_SPEAKING_RATE=1.3 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
USER 65534:65534
CMD ["python", "/opt/mms_service.py"]
