import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SetupScreen } from '@/components/omniquest/setup-screen'

const mockUploadDocument = vi.fn()
const mockGenerateGame = vi.fn()

vi.mock('@/lib/api', async () => {
  const actual = await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
  return {
    ...actual,
    uploadDocument: (...args: unknown[]) => mockUploadDocument(...args),
    generateGame: (...args: unknown[]) => mockGenerateGame(...args),
  }
})

function makeMockGauntletResponse(topic: string = 'Cell Biology') {
  return {
    session_id: 'sess-123',
    topic,
    difficulty: 'Medium',
    question_count: 5,
    gauntlet: [
      {
        stage: 1,
        tier: 1,
        question: 'Q1?',
        options: ['A', 'B', 'C', 'D'],
      },
    ],
  }
}

function createDeferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('Phase 5D Frontend Multimodal Integration', () => {
  afterEach(() => {
    cleanup()
    mockUploadDocument.mockReset()
    mockGenerateGame.mockReset()
    vi.restoreAllMocks()
  })

  it('api.uploadDocument and api.generateGame reject incomplete document references and preserve full pairs', async () => {
    const actualApi = await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
    const fetchMock = vi.spyOn(globalThis, 'fetch')

    // Incomplete upload response (document_id without document_token) must fail safely
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          filename: 'scan.pdf',
          text: 'Some text',
          character_count: 9,
          word_count: 2,
          document_id: 'doc-only',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    )

    const sampleFile = new File(['dummy'], 'scan.pdf', { type: 'application/pdf' })
    await expect(actualApi.uploadDocument(sampleFile)).rejects.toThrow(
      /incomplete document reference/i,
    )

    // Incomplete upload response (document_token without document_id) must fail and never leak token
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          filename: 'scan.pdf',
          text: 'Some text',
          character_count: 9,
          word_count: 2,
          document_token: 'secret-token-leak-check',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    )

    let caughtUploadErr = ''
    try {
      await actualApi.uploadDocument(sampleFile)
    } catch (err) {
      caughtUploadErr = err instanceof Error ? err.message : String(err)
    }
    expect(caughtUploadErr).toMatch(/incomplete document reference/i)
    expect(caughtUploadErr).not.toContain('secret-token-leak-check')

    // Incomplete options in generateGame must throw before fetch and never leak token
    await expect(
      actualApi.generateGame('Physics', 'General', { document_id: 'doc-only' }),
    ).rejects.toThrow(/both document_id and document_token/i)

    let caughtGenErr = ''
    try {
      await actualApi.generateGame('Physics', 'General', {
        document_token: 'secret-token-leak-check',
      })
    } catch (err) {
      caughtGenErr = err instanceof Error ? err.message : String(err)
    }
    expect(caughtGenErr).toMatch(/both document_id and document_token/i)
    expect(caughtGenErr).not.toContain('secret-token-leak-check')

    // Valid scanned-only upload followed by generateGame forwards both references together
    fetchMock.mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          filename: 'handwritten.pdf',
          text: '',
          character_count: 0,
          word_count: 0,
          document_id: 'doc-scan-1',
          document_token: 'tok-scan-1',
          has_visual_content: true,
          is_scanned_only: true,
          unit_count: 3,
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ),
    )

    const uploaded = await actualApi.uploadDocument(sampleFile)
    expect(uploaded.document_id).toBe('doc-scan-1')
    expect(uploaded.document_token).toBe('tok-scan-1')
    expect(uploaded.is_scanned_only).toBe(true)

    fetchMock.mockResolvedValueOnce(
      new Response(JSON.stringify(makeMockGauntletResponse('Electrostatics')), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    await actualApi.generateGame(null, 'General - Hard Level', {
      question_count: 10,
      difficulty: 'Hard',
      source_text: uploaded.text,
      document_id: uploaded.document_id,
      document_token: uploaded.document_token,
      generation_mode: 'Strict Material Only',
    })

    const lastCall = fetchMock.mock.calls.at(-1)
    expect(lastCall?.[0]).toContain('/generate-game')
    const sentBody = JSON.parse(String(lastCall?.[1]?.body))
    expect(sentBody.document_id).toBe('doc-scan-1')
    expect(sentBody.document_token).toBe('tok-scan-1')
    expect(sentBody.generation_mode).toBe('Strict Material Only')
  })

  it('accepts scanned-only upload, shows honest metadata, preserves refs across config edits, and forwards both refs', async () => {
    mockUploadDocument.mockResolvedValueOnce({
      filename: 'handwritten-notes.pdf',
      text: '',
      character_count: 0,
      word_count: 0,
      document_id: 'doc-scanned-abc',
      document_token: 'tok-scanned-secret',
      has_visual_content: true,
      is_scanned_only: true,
      unit_count: 4,
    })
    mockGenerateGame.mockResolvedValueOnce(makeMockGauntletResponse('Organic Chemistry'))

    const onStart = vi.fn()
    const { container } = render(<SetupScreen onStart={onStart} onHowTo={() => {}} />)

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    const file = new File(['%PDF'], 'handwritten-notes.pdf', { type: 'application/pdf' })
    fireEvent.change(fileInput, { target: { files: [file] } })

    await waitFor(() => {
      expect(screen.getByText('handwritten-notes.pdf')).toBeInTheDocument()
    })

    // Metadata shown accurately; token never displayed; OCR not claimed complete
    expect(screen.getByText(/4 pages/i)).toBeInTheDocument()
    expect(screen.getByText(/Scanned document detected/i)).toBeInTheDocument()
    expect(screen.getByText(/visual extraction runs on generate/i)).toBeInTheDocument()
    expect(screen.queryByText(/tok-scanned-secret/i)).not.toBeInTheDocument()

    // Strict mode & submit button must be enabled even though extracted text is ""
    const strictBtn = screen.getByRole('button', { name: /Strict material only/i })
    expect(strictBtn).not.toBeDisabled()
    fireEvent.click(strictBtn)

    // Changing topic, difficulty, and question count must NOT drop stored document references
    fireEvent.change(screen.getByLabelText(/Topic/i), { target: { value: 'Reaction Mechanisms' } })
    fireEvent.click(screen.getByRole('button', { name: /^Hard$/i }))
    fireEvent.click(screen.getByRole('button', { name: /10\s*questions/i }))

    const submitButtons = screen.getAllByRole('button', { name: /Enter the arena/i })
    const submitBtn = submitButtons[submitButtons.length - 1]
    expect(submitBtn).not.toBeDisabled()
    fireEvent.click(submitBtn)

    await waitFor(() => {
      expect(mockGenerateGame).toHaveBeenCalledTimes(1)
    })

    expect(mockGenerateGame).toHaveBeenCalledWith(
      'Reaction Mechanisms',
      'General - Hard Level',
      expect.objectContaining({
        question_count: 10,
        difficulty: 'Hard',
        document_id: 'doc-scanned-abc',
        document_token: 'tok-scanned-secret',
        generation_mode: 'Strict Material Only',
      }),
    )
    expect(onStart).toHaveBeenCalledTimes(1)
  })

  it('displays visual content metadata for mixed multimodal PPTX uploads', async () => {
    mockUploadDocument.mockResolvedValueOnce({
      filename: 'biology-deck.pptx',
      text: '[Slide 1] Mitochondria overview',
      character_count: 32,
      word_count: 4,
      document_id: 'doc-pptx-1',
      document_token: 'tok-pptx-1',
      has_visual_content: true,
      is_scanned_only: false,
      unit_count: 2,
    })

    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(fileInput, {
      target: {
        files: [
          new File(['ppt'], 'biology-deck.pptx', {
            type: 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
          }),
        ],
      },
    })

    await waitFor(() => {
      expect(screen.getByText('biology-deck.pptx')).toBeInTheDocument()
    })

    expect(screen.getByText(/2 slides/i)).toBeInTheDocument()
    expect(screen.getByText(/4 words/i)).toBeInTheDocument()
    expect(screen.getByText(/Visual content detected/i)).toBeInTheDocument()
    expect(screen.getByText(/visuals analyzed on generate/i)).toBeInTheDocument()
  })

  it('clears previous references on failed replacement upload and forwards only replacement refs on subsequent upload', async () => {
    mockUploadDocument
      .mockResolvedValueOnce({
        filename: 'first.pdf',
        text: 'First doc text',
        character_count: 14,
        word_count: 3,
        document_id: 'doc-first',
        document_token: 'tok-first',
        has_visual_content: false,
        is_scanned_only: false,
        unit_count: 1,
      })
      .mockRejectedValueOnce(new Error('Blank PDF rejected'))
      .mockResolvedValueOnce({
        filename: 'second.pdf',
        text: 'Second doc text',
        character_count: 15,
        word_count: 3,
        document_id: 'doc-second',
        document_token: 'tok-second',
        has_visual_content: false,
        is_scanned_only: false,
        unit_count: 2,
      })
    mockGenerateGame.mockResolvedValue(makeMockGauntletResponse('Replacement Topic'))

    // Case A: Upload first.pdf -> replace with failing bad.pdf -> stale first.pdf refs must be cleared!
    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(fileInput, {
      target: { files: [new File(['1'], 'first.pdf', { type: 'application/pdf' })] },
    })
    await waitFor(() => expect(screen.getByText('first.pdf')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /Remove uploaded file/i }))
    const dropLabel = container.querySelector('.upload-box') as HTMLElement
    fireEvent.drop(dropLabel, {
      dataTransfer: { files: [new File(['bad'], 'bad.pdf', { type: 'application/pdf' })] },
    })

    await waitFor(() => {
      expect(screen.getByText('Blank PDF rejected')).toBeInTheDocument()
    })
    expect(screen.queryByText('first.pdf')).not.toBeInTheDocument()

    // Uploading valid second.pdf after failure clears error and forwards second.pdf refs
    const secondInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(secondInput, {
      target: { files: [new File(['2'], 'second.pdf', { type: 'application/pdf' })] },
    })
    await waitFor(() => expect(screen.getByText('second.pdf')).toBeInTheDocument())

    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)
    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(1))
    expect(mockGenerateGame).toHaveBeenLastCalledWith(
      null,
      'General - Medium Level',
      expect.objectContaining({
        document_id: 'doc-second',
        document_token: 'tok-second',
      }),
    )

    // Case B: Fresh mount after failed upload cannot submit stale refs even with manual topic
    cleanup()
    mockUploadDocument.mockRejectedValueOnce(new Error('Corrupt file'))
    const secondRender = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const freshInput = secondRender.container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(freshInput, {
      target: { files: [new File(['x'], 'corrupt.pdf', { type: 'application/pdf' })] },
    })
    await waitFor(() => expect(screen.getByText('Corrupt file')).toBeInTheDocument())

    fireEvent.change(screen.getByLabelText(/Topic/i), { target: { value: 'Astronomy' } })
    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)
    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(2))
    expect(mockGenerateGame).toHaveBeenLastCalledWith(
      'Astronomy',
      'General - Medium Level',
      expect.objectContaining({
        document_id: null,
        document_token: null,
        source_text: null,
      }),
    )
  })

  it('rejects partial document-reference pairs from uploadDocument in SetupScreen without text fallback', async () => {
    const consoleSpy = vi.spyOn(console, 'log').mockImplementation(() => {})
    mockUploadDocument.mockResolvedValueOnce({
      filename: 'partial.pdf',
      text: 'Do not fall back to this text',
      character_count: 29,
      word_count: 7,
      document_id: 'doc-partial-only',
      document_token: null,
    })

    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(fileInput, {
      target: { files: [new File(['p'], 'partial.pdf', { type: 'application/pdf' })] },
    })

    await waitFor(() => {
      expect(screen.getByText(/incomplete document reference/i)).toBeInTheDocument()
    })
    expect(screen.queryByText('partial.pdf')).not.toBeInTheDocument()
    expect(consoleSpy).not.toHaveBeenCalled()
  })

  it('preserves topic-only and legacy text-only generation workflows', async () => {
    mockGenerateGame.mockResolvedValue(makeMockGauntletResponse('Web Fundamentals'))

    // 1. Topic-only generation
    render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    fireEvent.change(screen.getByLabelText(/Topic/i), { target: { value: 'HTTP Protocol' } })
    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)

    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(1))
    expect(mockGenerateGame).toHaveBeenLastCalledWith(
      'HTTP Protocol',
      'General - Medium Level',
      expect.objectContaining({
        source_text: null,
        document_id: null,
        document_token: null,
        generation_mode: 'AI Enhanced',
      }),
    )

    // 2. Legacy text-based document upload (no doc_id/doc_token)
    cleanup()
    mockUploadDocument.mockResolvedValueOnce({
      filename: 'legacy.txt',
      text: 'TCP ensures reliable ordered delivery of byte streams.',
      character_count: 54,
      word_count: 8,
    })
    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(fileInput, {
      target: { files: [new File(['tcp'], 'legacy.txt', { type: 'text/plain' })] },
    })
    await waitFor(() => expect(screen.getByText('legacy.txt')).toBeInTheDocument())

    fireEvent.change(screen.getByLabelText(/Topic/i), { target: { value: 'HTTP Protocol' } })
    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)
    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(2))
    expect(mockGenerateGame).toHaveBeenLastCalledWith(
      'HTTP Protocol',
      'General - Medium Level',
      expect.objectContaining({
        source_text: 'TCP ensures reliable ordered delivery of byte streams.',
        document_id: null,
        document_token: null,
      }),
    )
  })

  it('ignores stale concurrent upload completions, stale errors, and invalidated pending uploads', async () => {
    // 1. Upload A starts, Upload B starts, B succeeds first, A succeeds later -> B wins
    const defA1 = createDeferred<Record<string, unknown>>()
    const defB1 = createDeferred<Record<string, unknown>>()
    mockUploadDocument.mockReturnValueOnce(defA1.promise).mockReturnValueOnce(defB1.promise)
    mockGenerateGame.mockResolvedValueOnce(makeMockGauntletResponse('Latest Doc Topic'))

    const { container } = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement

    fireEvent.change(fileInput, {
      target: { files: [new File(['a'], 'stale-a.pdf', { type: 'application/pdf' })] },
    })
    fireEvent.change(fileInput, {
      target: { files: [new File(['b'], 'latest-b.pdf', { type: 'application/pdf' })] },
    })

    expect(screen.getByText(/Parsing document content/i)).toBeInTheDocument()

    defB1.resolve({
      filename: 'latest-b.pdf',
      text: 'Latest document content.',
      character_count: 24,
      word_count: 3,
      document_id: 'doc-latest-b',
      document_token: 'tok-latest-b',
      has_visual_content: false,
      is_scanned_only: false,
      unit_count: 2,
    })

    await waitFor(() => {
      expect(screen.getByText('latest-b.pdf')).toBeInTheDocument()
    })

    // Now older upload A resolves later; B's metadata and refs must remain active
    defA1.resolve({
      filename: 'stale-a.pdf',
      text: 'Stale document content.',
      character_count: 23,
      word_count: 3,
      document_id: 'doc-stale-a',
      document_token: 'tok-stale-a',
      has_visual_content: false,
      is_scanned_only: false,
      unit_count: 9,
    })

    await Promise.resolve()
    expect(screen.getByText('latest-b.pdf')).toBeInTheDocument()
    expect(screen.queryByText('stale-a.pdf')).not.toBeInTheDocument()
    expect(screen.getByText(/2 pages/i)).toBeInTheDocument()

    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)
    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(1))
    expect(mockGenerateGame).toHaveBeenLastCalledWith(
      null,
      'General - Medium Level',
      expect.objectContaining({
        document_id: 'doc-latest-b',
        document_token: 'tok-latest-b',
      }),
    )

    // 2. Upload A fails while Upload B is pending -> spinner stays active until B completes
    cleanup()
    const defA2 = createDeferred<Record<string, unknown>>()
    const defB2 = createDeferred<Record<string, unknown>>()
    mockUploadDocument.mockReturnValueOnce(defA2.promise).mockReturnValueOnce(defB2.promise)

    const r2 = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const input2 = r2.container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(input2, {
      target: { files: [new File(['a'], 'fail-a.pdf', { type: 'application/pdf' })] },
    })
    fireEvent.change(input2, {
      target: { files: [new File(['b'], 'good-b.pdf', { type: 'application/pdf' })] },
    })

    defA2.reject(new Error('Stale upload A failed'))
    await Promise.resolve()
    // Loading indicator must remain visible because latest upload B is still pending
    expect(screen.getByText(/Parsing document content/i)).toBeInTheDocument()
    expect(screen.queryByText('Stale upload A failed')).not.toBeInTheDocument()

    defB2.resolve({
      filename: 'good-b.pdf',
      text: 'Good B text.',
      character_count: 12,
      word_count: 3,
      document_id: 'doc-good-b',
      document_token: 'tok-good-b',
      has_visual_content: false,
      is_scanned_only: false,
      unit_count: 1,
    })
    await waitFor(() => expect(screen.getByText('good-b.pdf')).toBeInTheDocument())
    expect(screen.queryByText('Stale upload A failed')).not.toBeInTheDocument()

    // 3. Upload B succeeds first while A is pending, A fails later -> B stays intact;
    //    then Remove invalidates a still-pending upload so it cannot resurrect removed state.
    cleanup()
    const defA3 = createDeferred<Record<string, unknown>>()
    const defB3 = createDeferred<Record<string, unknown>>()
    mockUploadDocument.mockReturnValueOnce(defA3.promise).mockReturnValueOnce(defB3.promise)
    mockGenerateGame.mockResolvedValueOnce(makeMockGauntletResponse('Keep B'))

    const r3 = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const input3 = r3.container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(input3, {
      target: { files: [new File(['a'], 'late-fail-a.pdf', { type: 'application/pdf' })] },
    })
    fireEvent.change(input3, {
      target: { files: [new File(['b'], 'keeper-b.pdf', { type: 'application/pdf' })] },
    })

    defB3.resolve({
      filename: 'keeper-b.pdf',
      text: 'Keeper B content.',
      character_count: 17,
      word_count: 3,
      document_id: 'doc-keeper-b',
      document_token: 'tok-keeper-b',
      has_visual_content: false,
      is_scanned_only: false,
      unit_count: 1,
    })
    await waitFor(() => expect(screen.getByText('keeper-b.pdf')).toBeInTheDocument())

    defA3.reject(new Error('Stale error must be ignored'))
    await Promise.resolve()
    expect(screen.getByText('keeper-b.pdf')).toBeInTheDocument()
    expect(screen.queryByText('Stale error must be ignored')).not.toBeInTheDocument()

    // Now test removing B invalidates a still-pending upload A4
    cleanup()
    const defA4 = createDeferred<Record<string, unknown>>()
    const defB4 = createDeferred<Record<string, unknown>>()
    mockUploadDocument.mockReturnValueOnce(defA4.promise).mockReturnValueOnce(defB4.promise)

    const r4 = render(<SetupScreen onStart={() => {}} onHowTo={() => {}} />)
    const input4 = r4.container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(input4, {
      target: { files: [new File(['a'], 'ghost-a.pdf', { type: 'application/pdf' })] },
    })
    fireEvent.change(input4, {
      target: { files: [new File(['b'], 'temp-b.pdf', { type: 'application/pdf' })] },
    })

    defB4.resolve({
      filename: 'temp-b.pdf',
      text: 'Temp B.',
      character_count: 7,
      word_count: 2,
      document_id: 'doc-temp-b',
      document_token: 'tok-temp-b',
    })
    await waitFor(() => expect(screen.getByText('temp-b.pdf')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /Remove uploaded file/i }))
    expect(screen.queryByText('temp-b.pdf')).not.toBeInTheDocument()

    // Pending ghost-a completes after removal: must stay invalidated and not reappear
    defA4.resolve({
      filename: 'ghost-a.pdf',
      text: 'Ghost A.',
      character_count: 8,
      word_count: 2,
      document_id: 'doc-ghost-a',
      document_token: 'tok-ghost-a',
    })
    await Promise.resolve()
    expect(screen.queryByText('ghost-a.pdf')).not.toBeInTheDocument()
  })

  it('retains uploaded document and references to allow retry after failed game generation without re-uploading', async () => {
    mockUploadDocument.mockResolvedValueOnce({
      filename: 'scanned-notes.pdf',
      text: '',
      character_count: 0,
      word_count: 0,
      document_id: 'doc-retry-1',
      document_token: 'tok-retry-1',
      has_visual_content: true,
      is_scanned_only: true,
      unit_count: 3,
    })
    mockGenerateGame
      .mockRejectedValueOnce(new Error('Visual document extraction failed; please retry generating your game.'))
      .mockResolvedValueOnce(makeMockGauntletResponse('Cellular Respiration'))

    const onStart = vi.fn()
    const { container } = render(<SetupScreen onStart={onStart} onHowTo={() => {}} />)

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement
    fireEvent.change(fileInput, {
      target: { files: [new File(['%PDF'], 'scanned-notes.pdf', { type: 'application/pdf' })] },
    })
    await waitFor(() => expect(screen.getByText('scanned-notes.pdf')).toBeInTheDocument())

    // First attempt fails
    fireEvent.click(screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!)
    await waitFor(() => {
      expect(
        screen.getByText('Visual document extraction failed; please retry generating your game.'),
      ).toBeInTheDocument()
    })

    // Uploaded document remains displayed and ready for retry without re-uploading
    expect(screen.getByText('scanned-notes.pdf')).toBeInTheDocument()
    expect(onStart).not.toHaveBeenCalled()

    // Second attempt succeeds with identical document references
    const retryBtn = screen.getAllByRole('button', { name: /Enter the arena/i }).at(-1)!
    expect(retryBtn).not.toBeDisabled()
    fireEvent.click(retryBtn)

    await waitFor(() => expect(mockGenerateGame).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(onStart).toHaveBeenCalledTimes(1))

    expect(mockUploadDocument).toHaveBeenCalledTimes(1)
    expect(mockGenerateGame.mock.calls[0]?.[2]).toEqual(
      expect.objectContaining({
        document_id: 'doc-retry-1',
        document_token: 'tok-retry-1',
      }),
    )
    expect(mockGenerateGame.mock.calls[1]?.[2]).toEqual(
      expect.objectContaining({
        document_id: 'doc-retry-1',
        document_token: 'tok-retry-1',
      }),
    )
  })
})
