# Homebrew formula template for datapi.
#
# This file is the source template for the formula that lives in the
# creova-gif/homebrew-tap repository as Formula/datapi.rb.
#
# On each release (see docs/RELEASING.md):
#   1. Replace @VERSION@ with the released version (e.g. 0.2.0).
#   2. Replace @SDIST_SHA256@ with the sha256 of the PyPI sdist:
#        curl -sL https://pypi.org/pypi/datapi-cli/json | python3 -c \
#          "import json,sys; print([u for u in json.load(sys.stdin)['urls'] if u['packagetype']=='sdist'][0]['digests']['sha256'])"
#   3. Copy this file to homebrew-tap/Formula/datapi.rb and commit.
#
# The core package is zero-dependency, so no `resource` blocks are needed.

class Datapi < Formula
  include Language::Python::Virtualenv

  desc "Schema-to-API engine generating OpenAPI 3.1, FastAPI, and multi-cloud Terraform"
  homepage "https://github.com/creova-gif/datapi"
  url "https://files.pythonhosted.org/packages/source/d/datapi-cli/datapi_cli-@VERSION@.tar.gz"
  sha256 "@SDIST_SHA256@"
  license "MIT"

  depends_on "python@3.12"

  def install
    virtualenv_install_with_resources
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/datapi --version")

    (testpath/"data.csv").write <<~EOS
      id,name
      1,widget
    EOS
    system bin/"datapi", "generate", "--data", "data.csv", "--out", "out"
    assert_path_exists testpath/"out/app/main.py"
  end
end
