import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  ACCURACY_DONUT_CIRCUMFERENCE,
  AccuracyDonut,
  ResultsScreen,
  getAccuracyDonutOffset,
} from '@/components/omniquest/results-screen'
import type { AnswerRecord } from '@/lib/quiz-data'

const mockSaveCompletedGame = vi.fn()

vi.mock('@/lib/game-storage', async () => {
  const actual = await vi.importActual<typeof import('@/lib/game-storage')>('@/lib/game-storage')
  return {
    ...actual,
    saveCompletedGame: (...args: unknown[]) => mockSaveCompletedGame(...args),
  }
})

function buildAnswers(correctCount: number, totalCount: number): AnswerRecord[] {
  return Array.from({ length: totalCount }, (_, index) => {
    const isCorrect = index < correctCount
    return {
      questionId: `stage-${index + 1}`,
      stage: index + 1,
      prompt: `Question ${index + 1}?`,
      selectedIndex: isCorrect ? 0 : 1,
      selectedAnswer: isCorrect ? 'Option A' : 'Option B',
      correctAnswer: 'Option A',
      explanation: `Explanation ${index + 1}`,
      isCorrect,
      responseTimeMs: 4000,
      pointsEarned: isCorrect ? 180 : 0,
    }
  })
}

describe('AccuracyDonut SVG visualization', () => {
  afterEach(() => {
    cleanup()
  })

  beforeEach(() => {
    mockSaveCompletedGame.mockClear()
  })

  it.each([
    { accuracy: 0, expectedFractionFilled: 0 },
    { accuracy: 25, expectedFractionFilled: 0.25 },
    { accuracy: 50, expectedFractionFilled: 0.5 },
    { accuracy: 75, expectedFractionFilled: 0.75 },
    { accuracy: 85, expectedFractionFilled: 0.85 },
    { accuracy: 100, expectedFractionFilled: 1 },
  ])(
    'computes exact stroke-dashoffset and SVG attributes for $accuracy% accuracy',
    ({ accuracy, expectedFractionFilled }) => {
      const correctCount = Math.round((accuracy / 100) * 20)
      const missedCount = 20 - correctCount

      render(
        <AccuracyDonut
          accuracy={accuracy}
          correctCount={correctCount}
          missedCount={missedCount}
          hasAnswers={true}
        />,
      )

      const container = screen.getByRole('img', {
        name: `${accuracy}% accuracy (${correctCount} correct, ${missedCount} missed)`,
      })
      expect(container).toBeInTheDocument()

      const trackRing = screen.getByTestId('accuracy-track-ring')
      expect(trackRing).toHaveAttribute('stroke', '#f36e82')

      const progressRing = screen.getByTestId('accuracy-progress-ring')
      const expectedOffset = ACCURACY_DONUT_CIRCUMFERENCE * (1 - expectedFractionFilled)
      expect(getAccuracyDonutOffset(accuracy)).toBeCloseTo(expectedOffset, 6)
      expect(Number(progressRing.getAttribute('stroke-dasharray'))).toBeCloseTo(
        ACCURACY_DONUT_CIRCUMFERENCE,
        6,
      )
      expect(Number(progressRing.getAttribute('stroke-dashoffset'))).toBeCloseTo(
        expectedOffset,
        6,
      )
      expect(progressRing).toHaveAttribute('transform', 'rotate(-90 66 66)')
      expect(progressRing).toHaveAttribute('stroke-opacity', accuracy === 0 ? '0' : '1')
    },
  )

  it('renders neutral empty track and 0% aria-label on immediate 0-answer forfeit', () => {
    render(
      <ResultsScreen
        topic="Biology"
        difficulty="Medium"
        answers={[]}
        totalStages={20}
        isForfeit={true}
        onPlayAgain={() => {}}
      />,
    )

    const donut = screen.getByRole('img', {
      name: '0% accuracy (no stages completed)',
    })
    expect(donut).toBeInTheDocument()

    const trackRing = screen.getByTestId('accuracy-track-ring')
    expect(trackRing).toHaveAttribute('stroke', '#202f51')

    const progressRing = screen.getByTestId('accuracy-progress-ring')
    expect(Number(progressRing.getAttribute('stroke-dashoffset'))).toBeCloseTo(
      ACCURACY_DONUT_CIRCUMFERENCE,
      6,
    )
    expect(progressRing).toHaveAttribute('stroke-opacity', '0')
    expect(mockSaveCompletedGame).not.toHaveBeenCalled()
  })

  it('renders 85% accuracy (17/20) accurately without modifying math or saveCompletedGame', () => {
    const answers = buildAnswers(17, 20)
    const { container } = render(
      <ResultsScreen
        topic="Photosynthesis"
        difficulty="Medium"
        answers={answers}
        totalStages={20}
        onPlayAgain={() => {}}
      />,
    )

    const mainEl = container.querySelector('main')
    expect(mainEl).toHaveClass('flex-1', 'min-h-0', 'overflow-y-auto')

    const donut = screen.getByRole('img', {
      name: '85% accuracy (17 correct, 3 missed)',
    })
    expect(donut).toBeInTheDocument()

    const progressRing = screen.getByTestId('accuracy-progress-ring')
    const expectedOffset = ACCURACY_DONUT_CIRCUMFERENCE * 0.15
    expect(Number(progressRing.getAttribute('stroke-dashoffset'))).toBeCloseTo(
      expectedOffset,
      6,
    )
    expect(progressRing).toHaveAttribute('stroke-opacity', '1')

    expect(mockSaveCompletedGame).toHaveBeenCalledTimes(1)
    expect(mockSaveCompletedGame).toHaveBeenCalledWith(
      expect.objectContaining({
        topic: 'Photosynthesis',
        stagesCompleted: 20,
        totalStages: 20,
        correctCount: 17,
        accuracy: 85,
      }),
    )
  })
})
