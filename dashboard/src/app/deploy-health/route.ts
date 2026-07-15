import { NextResponse } from 'next/server'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'

export const dynamic = 'force-dynamic'
export const runtime = 'nodejs'

export async function GET() {
  try {
    const [artifactSha, buildId] = await Promise.all([
      readFile(join(process.cwd(), '.next', 'ralph-artifact-sha'), 'utf8'),
      readFile(join(process.cwd(), '.next', 'BUILD_ID'), 'utf8'),
    ])
    return NextResponse.json({
      status: 'ok',
      service: 'ralph-dashboard',
      artifact_sha: artifactSha.trim(),
      build_id: buildId.trim(),
    })
  } catch {
    return NextResponse.json(
      { status: 'unavailable', service: 'ralph-dashboard' },
      { status: 503 },
    )
  }
}
