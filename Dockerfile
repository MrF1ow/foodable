FROM oven/bun:1.4.5 AS base
WORKDIR /app
ENV NODE_ENV=production
COPY package.json bun.lock ./
COPY apps/server/package.json apps/server/
COPY packages/tokens/package.json packages/tokens/
COPY packages/widgets/package.json packages/widgets/
# The web's typed client for the Python api (@foodable/contract).
COPY packages/contract/package.json packages/contract/
RUN bun install --frozen-lockfile --production
COPY . .
RUN bun run gen:all
USER bun
# The app reads ./public and ./src relative to its own directory.
WORKDIR /app/apps/server
EXPOSE 8080
CMD ["bun", "--smol", "src/index.ts"]
