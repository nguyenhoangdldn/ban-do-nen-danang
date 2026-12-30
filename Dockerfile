FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY tao_ban_do_nen_a3.py web_app.py index.html ./

RUN useradd -m -u 1000 user && chown -R user:user /app
USER user

ENV HOME=/home/user \
    PORT=7860 \
    HEADLESS=1 \
    PYTHONUNBUFFERED=1

EXPOSE 7860

CMD ["python", "web_app.py"]
