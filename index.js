/**
 * Registers direct OpenCASCADE B-rep kernel access.
 */
import { createBrepTool } from './lib/tool.js'

export const inject = ['tools']

export function apply(ctx) {
  ctx.effect(() => ctx.tools.register(createBrepTool()))
}
