import fs from 'node:fs'
import path from 'node:path'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { OmniQuestApp } from '@/components/omniquest/omniquest-app'
import { SetupScreen } from '@/components/omniquest/setup-screen'
import { TrophyRoom } from '@/components/omniquest/trophy-room'

const mockUploadDocument = vi.fn()

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
  return {
    ...actual,
    uploadDocument: (...args: unknown[]) => mockUploadDocument(...args),
  }
})

describe('Home Screen layout, viewport lock, and SetupScreen cleanup', () => {
  afterEach(() => {
    cleanup()
    mockUploadDocument.mockReset()
  })

  it('locks html/body to height 100% + overflow hidden and configures .app-shell cleanly', () => {
    const cssPath = path.resolve(process.cwd(), 'app', 'globals.css')
    const css = fs.readFileSync(cssPath, 'utf-8')

    const htmlBodyMatch = css.match(/html,\s*body\s*\{([^}]*)\}/)
    expect(htmlBodyMatch).not.toBeNull()
    const htmlBodyRules = htmlBodyMatch?.[1] ?? ''
    expect(htmlBodyRules).toContain('height: 100%;')
    expect(htmlBodyRules).toContain('margin: 0;')
    expect(htmlBodyRules).toContain('overflow: hidden;')

    expect(css).toMatch(/@layer components\s*\{[\s\S]*\.app-shell\s*\{/)
    const shellMatch = css.match(/\.app-shell\s*\{([^}]*)\}/)
    expect(shellMatch).not.toBeNull()
    const shellBody = shellMatch?.[1] ?? ''

    const vhIndex = shellBody.indexOf('height: 100vh;')
    const dvhIndex = shellBody.indexOf('height: 100dvh;')
    const pctIndex = shellBody.indexOf('height: 100%;')
    expect(vhIndex).toBeGreaterThan(-1)
    expect(dvhIndex).toBeGreaterThan(vhIndex)
    expect(pctIndex).toBeGreaterThan(dvhIndex)
    expect(shellBody).toContain('min-height: 100%;')
    expect(shellBody).toContain('max-height: 100%;')
    expect(shellBody).toContain('overflow: hidden;')

    expect(css).not.toContain('border-right-color: #f36e82')

    const layoutPath = path.resolve(process.cwd(), 'app', 'layout.tsx')
    const layoutSource = fs.readFileSync(layoutPath, 'utf-8')
    expect(layoutSource).toContain('className="dark h-full overflow-hidden"')
    expect(layoutSource).toContain('h-full m-0 overflow-hidden')
  })

  it('renders OmniQuestApp shell with full-height SideNav, spacious SetupScreen, and single HowToPlayModal', () => {
    const { container } = render(<OmniQuestApp />)

    const shell = container.querySelector('.app-shell')
    expect(shell).toBeInTheDocument()
    expect(shell).toHaveClass('flex', 'h-full', 'max-h-full', 'w-full', 'overflow-hidden')

    const sideNav = container.querySelector('aside')
    expect(sideNav).toBeInTheDocument()
    expect(sideNav).toHaveClass('h-full', 'lg:flex', 'flex-col')

    const scrollContainer = screen.getByTestId('setup-scroll-container')
    expect(scrollContainer).toHaveClass('flex-1', 'min-h-0', 'overflow-y-auto')

    const mainGrid = screen.getByTestId('setup-main-grid')
    expect(mainGrid).toHaveClass('xl:grid-cols-[minmax(0,1fr)_310px]')

    const howToButtons = screen.getAllByRole('button', { name: /How to play/i })
    fireEvent.click(howToButtons[howToButtons.length - 1])

    const dialogs = screen.getAllByRole('dialog')
    expect(dialogs).toHaveLength(1)
  })

  it('aligns upload copy to Max 10MB and resets Strict material only selection when file is removed', async () => {
    mockUploadDocument.mockResolvedValue({
      filename: 'biology-notes.txt',
      text: 'Photosynthesis converts light energy into chemical energy.',
      character_count: 58,
      word_count: 8,
    })

    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)

    expect(screen.getByText(/Max 10MB/i)).toBeInTheDocument()
    expect(screen.queryByText(/Max 25MB/i)).not.toBeInTheDocument()

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    expect(fileInput).toBeInTheDocument()

    const file = new File(['Photosynthesis converts light energy.'], 'biology-notes.txt', {
      type: 'text/plain',
    })
    fireEvent.change(fileInput, { target: { files: [file] } })

    await waitFor(() => {
      expect(screen.getByText('biology-notes.txt')).toBeInTheDocument()
    })

    const strictButton = screen.getByRole('button', { name: /Strict material only/i })
    const enhancedButton = screen.getByRole('button', { name: /AI enhanced/i })

    expect(strictButton).not.toBeDisabled()
    fireEvent.click(strictButton)
    expect(strictButton).toHaveClass('selected')
    expect(enhancedButton).not.toHaveClass('selected')

    const removeButton = screen.getByRole('button', { name: /Remove uploaded file/i })
    fireEvent.click(removeButton)

    expect(strictButton).toBeDisabled()
    expect(strictButton).not.toHaveClass('selected')
    expect(enhancedButton).toHaveClass('selected')
  })

  it('applies min-h-0 to TrophyRoom scroll container for consistent flex scrolling', () => {
    const { container } = render(<TrophyRoom initialTab="trophies" />)
    const mainEl = container.querySelector('main')
    expect(mainEl).toHaveClass('flex-1', 'min-h-0', 'overflow-y-auto')
  })
})
