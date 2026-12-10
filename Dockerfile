# =============================================================================
# Build stage: Compile dependencies and create wheels
# =============================================================================
FROM python:3.14-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Build wheels for the project and its dependencies (declared in pyproject.toml)
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --upgrade pip && \
    pip wheel --no-cache-dir --wheel-dir /wheels .

# =============================================================================
# Runtime stage: Minimal image with only runtime dependencies
# =============================================================================
FROM python:3.14-slim

WORKDIR /app

# Install only runtime dependencies (no gcc, no build tools)
# Keep image as lean as possible for fast cold starts
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && apt-get clean

# Copy pre-built wheels from builder stage
COPY --from=builder /wheels /wheels

# Install the application and its dependencies from wheels (much faster than
# building). The app installs as the `src` package with its metadata, so the
# version comes from importlib.metadata; pip byte-compiles everything it installs.
RUN pip install --upgrade pip && \
    pip install --no-cache-dir --no-deps /wheels/*.whl && \
    rm -rf /wheels

# Create a non-root user to run the app
RUN useradd -m -u 1000 mcp && chown -R mcp:mcp /app
USER mcp

# Set environment variables for optimal performance
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV HOST=0.0.0.0
ENV PORT=8080

# Expose port 8080 for HTTP access
EXPOSE 8080

# Lightweight health check that doesn't trigger service initialization
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://localhost:%s/app/health' % (os.environ.get('PORT') or '8080'), timeout=2).read()" || exit 1

# The entry point validates MCP_API_KEY, refuses an unauthenticated start on a
# non-loopback HOST (exit 1), and runs uvicorn itself (uvloop, httptools, one
# process, warning log level, no access log). Never run `uvicorn` on the module
# directly: that would skip those checks.
CMD ["python", "-m", "src.server_remote"]
