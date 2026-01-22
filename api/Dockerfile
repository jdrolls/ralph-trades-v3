FROM oven/bun:1

WORKDIR /app

COPY package.json bun.lockb* ./
RUN bun install --frozen-lockfile

COPY . .

ENV PORT=4000
EXPOSE 4000

CMD ["bun", "run", "start"]
