class AyzeksConverter < Formula
  desc "Convert HEIC, PDF, EPUB, Office, iWork and video files with one command"
  homepage "https://github.com/MathematicLove/homebrew-converter"
  url "https://github.com/MathematicLove/homebrew-converter/archive/refs/tags/v1.2.0.tar.gz"
  sha256 "33ad84559cabf7249c0b460281e53b7a43aa5215c71601e0adf6784181fe2c25"
  license "MIT"
  head "https://github.com/MathematicLove/homebrew-converter.git", branch: "main"

  depends_on :macos
  depends_on "python@3.13"

  conflicts_with "imagemagick", because: "both install a `convert` executable"

  def install
    bin.install "bin/convert"
    libexec.install Dir["libexec/*"]
    zsh_completion.install "completions/_convert"
  end

  def caveats
    <<~EOS
      Python dependencies (PyMuPDF, pdf2docx) are installed on first use into
        ~/.local/share/macos-converter/venv
      To install them right away, run:
        convert --setup

      zsh ships an ImageMagick completion for `convert`. To get the converter
      completion on Tab, add this line to ~/.zshrc after compinit:
        compdef _convert convert
    EOS
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/convert --version")
    assert_match "pdf-png", shell_output("#{bin}/convert --help")
  end
end
