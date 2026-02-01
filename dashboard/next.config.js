/** @type {import('next').NextConfig} */
const nextConfig = {
  // Proxy API requests to the Hono API server
  // This allows the dashboard to work via Cloudflare tunnel (port 3000 only)
  async rewrites() {
    return [
      {
        source: '/api/:path*',
        destination: 'http://localhost:4000/api/:path*',
      },
    ]
  },
}

module.exports = nextConfig
