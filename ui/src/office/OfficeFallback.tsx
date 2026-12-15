"use client";

import { Component, type ReactNode } from "react";
import { Button } from "@/components/ui";

/** If the 3D office can't draw (no WebGL, or the scene throws), say so in its place and
 * keep the rest of the workspace. "Try again" mounts a fresh canvas. */
export class OfficeBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null };
  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }
  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    const noWebGL = /webgl/i.test(error.message);
    return (
      <div className="relative flex h-full items-center justify-center p-6">
        <div role="alert" className="max-w-sm rounded-xl border border-black/10 bg-white p-4 text-center text-[#1b1d22] shadow-lg">
          <div className="text-sm font-medium">The 3D office can&apos;t be shown</div>
          <p className="mb-3 mt-1 text-xs text-[#5b606b]">
            {noWebGL
              ? "This browser couldn't start WebGL. That can happen over Remote Desktop or with hardware acceleration turned off. Everything else still works."
              : `Something in the scene failed: ${error.message}`}
          </p>
          <Button size="sm" className="!border-black/10 !bg-white !text-[#1b1d22] hover:!bg-black/5" onClick={() => this.setState({ error: null })}>
            Try again
          </Button>
        </div>
      </div>
    );
  }
}
