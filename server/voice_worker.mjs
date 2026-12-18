#!/usr/bin/env node
// Local-only SenseVoice transcription. No network access is performed here.
import { createRequire } from 'node:module'
import { existsSync } from 'node:fs'
import { performance } from 'node:perf_hooks'

const require = createRequire(import.meta.url)
const sherpa = require('/opt/dsh/node_modules/sherpa-onnx-node')

function fail(message) {
  process.stderr.write(`${message}\n`)
  process.exit(1)
}

const [wavPath, modelDir, vadPath, languageArg, threadsArg] = process.argv.slice(2)
if (!wavPath || !modelDir) fail('usage: voice_worker.mjs <wav> <model-dir> [vad] [language] [threads]')
const model = `${modelDir}/model.int8.onnx`
const tokens = `${modelDir}/tokens.txt`
if (!existsSync(wavPath) || !existsSync(model) || !existsSync(tokens)) fail('voice model or WAV is missing')
const language = ['auto', 'zh', 'en', 'yue', 'ja', 'ko'].includes(languageArg) ? languageArg : 'auto'
const threads = Math.max(1, Math.min(8, Number(threadsArg) || 4))

const nativeConfig = {
  featConfig: { sampleRate: 16000, featureDim: 80 },
  modelConfig: {
    senseVoice: { model, language, useInverseTextNormalization: 1 },
    tokens, numThreads: threads, provider: 'cpu', debug: 0,
  },
}
const recognizer = new sherpa.OfflineRecognizer(nativeConfig)
const wave = sherpa.readWave(wavPath)
if (wave.sampleRate !== 16000) fail(`expected 16 kHz WAV, got ${wave.sampleRate}`)
const samples = wave.samples
if (!samples || !samples.length) fail('empty waveform')
if (samples.length / 16000 > 600) fail('audio exceeds ten-minute safety limit')

const started = performance.now()
const texts = []
let segments = 0
const decodeOne = speech => {
  if (!speech || !speech.length) return
  const stream = recognizer.createStream()
  stream.acceptWaveform({ sampleRate: 16000, samples: speech })
  recognizer.decode(stream)
  const text = (recognizer.getResult(stream).text || '').trim()
  if (text) texts.push(text)
  segments++
}

if (vadPath && existsSync(vadPath)) {
  const detector = new sherpa.Vad({
    sileroVad: {
      model: vadPath, threshold: 0.5, minSilenceDuration: 0.5,
      minSpeechDuration: 0.25, maxSpeechDuration: 30, windowSize: 512,
    },
    sampleRate: 16000, numThreads: threads, provider: 'cpu', debug: 0,
  }, 31.5)
  const onsetPadding = Math.round(0.2 * 16000)
  let first = true
  const drain = () => {
    while (!detector.isEmpty()) {
      const segment = detector.front(false)
      let speech = segment.samples
      if (first) {
        first = false
        const from = Math.max(0, segment.start - onsetPadding)
        if (from < segment.start) {
          const restored = new Float32Array(segment.start - from + speech.length)
          restored.set(samples.subarray(from, segment.start))
          restored.set(speech, segment.start - from)
          speech = restored
        }
      }
      decodeOne(speech)
      detector.pop()
    }
  }
  for (let offset = 0; offset < samples.length; offset += 512) {
    detector.acceptWaveform(samples.subarray(offset, offset + 512))
    drain()
  }
  detector.flush()
  drain()
} else {
  decodeOne(samples)
}

const result = {
  text: texts.join(' ').trim(),
  audio_seconds: samples.length / 16000,
  inference_seconds: (performance.now() - started) / 1000,
  segments,
  language,
  model: 'SenseVoiceSmall-int8-local',
}
process.stdout.write(`${JSON.stringify(result)}\n`, () => process.exit(0))
