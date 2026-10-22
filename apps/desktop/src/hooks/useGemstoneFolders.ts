import { useCallback, useEffect, useRef, useState } from 'react'

export function useGemstoneFolders() {
  const [inputDir, setInputDirState] = useState('')
  const [outputDir, setOutputDirState] = useState('')
  const [metadataFilePath, setMetadataFilePathState] = useState('')
  const input = useRef('')
  const output = useRef('')
  const metadata = useRef('')

  useEffect(() => {
    void window.api.invoke('prefs:load-gemstone-folders').then(saved => {
      if (saved.inputDir) { input.current = saved.inputDir; setInputDirState(saved.inputDir) }
      if (saved.outputDir) { output.current = saved.outputDir; setOutputDirState(saved.outputDir) }
      if (saved.metadataFilePath) { metadata.current = saved.metadataFilePath; setMetadataFilePathState(saved.metadataFilePath) }
    })
  }, [])

  const persist = useCallback(() => {
    void window.api.invoke('prefs:save-gemstone-folders', {
      inputDir: input.current || null,
      outputDir: output.current || null,
      metadataFilePath: metadata.current || null,
    })
  }, [])
  const setInputDir = useCallback((value: string) => { input.current = value; setInputDirState(value); persist() }, [persist])
  const setOutputDir = useCallback((value: string) => { output.current = value; setOutputDirState(value); persist() }, [persist])
  const setMetadataFilePath = useCallback((value: string) => { metadata.current = value; setMetadataFilePathState(value); persist() }, [persist])
  return { inputDir, outputDir, metadataFilePath, setInputDir, setOutputDir, setMetadataFilePath }
}
