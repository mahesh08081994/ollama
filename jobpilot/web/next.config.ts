import type { NextConfig } from "next";

const config: NextConfig = {
  // Container Apps serves this from a slim image; standalone keeps it small.
  output: "standalone",
  reactStrictMode: true,
};

export default config;
