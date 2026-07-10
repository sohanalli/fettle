import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Proxy API calls to the FastAPI backend so the browser only ever talks to this
  // server's origin. That makes the dashboard work identically from localhost, the
  // LAN (<mac>.local), or a Tailscale address — no CORS, no per-host API base, and
  // no IPv4/IPv6 socket mismatches. Override the target with BACKEND_ORIGIN.
  async rewrites() {
    const backend = process.env.BACKEND_ORIGIN ?? "http://127.0.0.1:8400";
    return [
      { source: "/api/:path*", destination: `${backend}/api/:path*` },
      { source: "/auth/:path*", destination: `${backend}/auth/:path*` },
    ];
  },
};

export default nextConfig;
