# ============================================================
# Frontend – Multi-Stage Build
# Stage 1: Node.js baut Vite/React App
# Stage 2: Nginx served fertige Assets + Proxy zu Backend
#
# Hinweis: Die finale nginx.conf wird per docker-compose Volume
# aus nginx/nginx.conf gemountet (überschreibt diese Fallback-Config).
# ============================================================

# ----- Stage 1: Builder -----
FROM node:22-alpine AS builder

WORKDIR /app

# Erst nur package files kopieren → besseres Layer-Caching
COPY package.json package-lock.json* ./

RUN npm ci --frozen-lockfile

# Quellcode kopieren und build starten
COPY . .

RUN npm run build

# ----- Stage 2: Nginx -----
FROM nginx:1.27-alpine

# Fertige Assets aus Stage 1 kopieren
COPY --from=builder /app/dist /usr/share/nginx/html

# Nginx-Config aus dem frontend/-Ordner (wird zur Laufzeit per Volume überschrieben)
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
