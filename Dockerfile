FROM python:3.11-slim

# Install system dependencies (ffmpeg required for whisper and yt-dlp)
RUN apt-get update && apt-get install -y \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Add a non-root user specifically required by Hugging Face Spaces
RUN useradd -m -u 1000 user

# Set working directory
WORKDIR /app

# Copy backend requirements first to cache docker layers
COPY backend/requirements.txt ./backend/
# Install CPU-only torch first to prevent CUDA packages being pulled in by openai-whisper
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir -r backend/requirements.txt

# Copy all source files
COPY . .

# Create the data directory and grant permissions to the 'user'
RUN mkdir -p /app/data && chown -R user:user /app

# Switch to the non-root user
USER user

# Hugging face specific path linking
ENV PATH="/home/user/.local/bin:$PATH"
ENV DATA_DIR="/app/data"

# Hugging Face explicitly listens on 7860
EXPOSE 7860

# Set working directory to backend where main.py exists
WORKDIR /app/backend

# Start Uvicorn process on HF required port 7860
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "7860"]
