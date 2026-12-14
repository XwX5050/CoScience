!macro NSIS_HOOK_POSTINSTALL
  FileOpen $1 "$INSTDIR\download-models.cmd" w
  FileWrite $1 '@echo off$\r$\n'
  FileWrite $1 'chcp 65001 >nul$\r$\n'
  FileWrite $1 '"%~dp0coscience-sidecar\coscience-sidecar.exe" --download-models --models-dir "%LOCALAPPDATA%\CoScience\models" --mirror cn %*$\r$\n'
  FileWrite $1 'if errorlevel 1 ($\r$\n'
  FileWrite $1 '  echo.$\r$\n'
  FileWrite $1 '  echo 模型下载失败，请检查网络连接后重试。$\r$\n'
  FileWrite $1 '  pause$\r$\n'
  FileWrite $1 '  exit /b 1$\r$\n'
  FileWrite $1 ')$\r$\n'
  FileClose $1

  ${IfNot} ${Silent}
    ReadEnvStr $0 "COSCIENCE_SKIP_MODEL_DOWNLOAD"
    ${If} $0 != "1"
      DetailPrint "正在通过国内镜像源（ModelScope / hf-mirror）下载本地 AI 模型（约 2.1 GB），请保持网络畅通…"
      nsExec::ExecToLog '"$INSTDIR\coscience-sidecar\coscience-sidecar.exe" --download-models --models-dir "$LOCALAPPDATA\CoScience\models" --mirror cn'
      Pop $0
      ${If} $0 != "0"
        MessageBox MB_OK|MB_ICONEXCLAMATION "本地 AI 模型自动下载未完成（退出码 $0）。$\r$\n$\r$\nCoScience 已安装，您仍可正常阅读 PDF 和使用在线 AI 侧聊；如需离线解析与本地向量检索，请稍后双击安装目录下的 download-models.cmd 重试。"
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!macro NSIS_HOOK_POSTUNINSTALL
  Delete "$INSTDIR\download-models.cmd"
!macroend
