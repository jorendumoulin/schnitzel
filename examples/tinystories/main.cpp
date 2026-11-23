// TinyStories runner on the ExecuTorch C++ runtime.
//
//   tinystories <model.pte> <tokenizer.bin> [options]
//
// With --prompt it generates one story and exits. Without it, it reads prompts
// from stdin and keeps going until an empty line or EOF.
//
// The .pte (see export.py) runs one decode step per call:
//   forward(token: int64[1], pos: int64[1]) -> logits: float32[vocab]
// and keeps its KV cache internally. Every prompt starts again at pos 0.

#include "tokenizer.h"

#include <executorch/extension/module/module.h>
#include <executorch/extension/tensor/tensor.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <numeric>
#include <random>
#include <string>
#include <vector>

using executorch::aten::ScalarType;
using executorch::extension::from_blob;
using executorch::extension::Module;
using executorch::runtime::EValue;

namespace {

struct Options {
  std::string model, tokenizer, prompt;
  int max_seq_len = 256; // must match the export (stories15M: 256)
  float temperature = 0.8f;
  float topp = 0.9f;
  unsigned seed = std::random_device{}();
};

[[noreturn]] void usage(const char *argv0) {
  std::cerr << "usage: " << argv0 << " <model.pte> <tokenizer.bin> [options]\n"
            << "  -p, --prompt <text>   generate once and exit (default: interactive)\n"
            << "  -t, --temp <f>        sampling temperature, 0 = greedy (default 0.8)\n"
            << "      --topp <f>        nucleus sampling threshold (default 0.9)\n"
            << "  -n, --seq-len <n>     max sequence length (default 256)\n"
            << "  -s, --seed <n>        RNG seed\n";
  std::exit(1);
}

Options parse(int argc, char **argv) {
  Options o;
  std::vector<std::string> pos;
  for (int i = 1; i < argc; ++i) {
    std::string a = argv[i];
    auto next = [&]() -> std::string {
      if (++i >= argc)
        usage(argv[0]);
      return argv[i];
    };
    if (a == "-p" || a == "--prompt") o.prompt = next();
    else if (a == "-t" || a == "--temp") o.temperature = std::stof(next());
    else if (a == "--topp") o.topp = std::stof(next());
    else if (a == "-n" || a == "--seq-len") o.max_seq_len = std::stoi(next());
    else if (a == "-s" || a == "--seed") o.seed = std::stoul(next());
    else if (a == "-h" || a == "--help" || a[0] == '-') usage(argv[0]);
    else pos.push_back(a);
  }
  if (pos.size() != 2)
    usage(argv[0]);
  o.model = pos[0];
  o.tokenizer = pos[1];
  return o;
}

class Sampler {
public:
  Sampler(float temperature, float topp, unsigned seed)
      : temperature_(temperature), topp_(topp), rng_(seed) {}

  int sample(const float *logits, size_t n) {
    if (temperature_ <= 0.0f)
      return static_cast<int>(std::max_element(logits, logits + n) - logits);

    // softmax(logits / T)
    probs_.resize(n);
    float max = *std::max_element(logits, logits + n);
    float sum = 0.0f;
    for (size_t i = 0; i < n; ++i)
      sum += probs_[i] = std::exp((logits[i] - max) / temperature_);
    for (auto &p : probs_)
      p /= sum;

    // top-p: sample only from the smallest set of tokens whose mass >= topp
    idx_.resize(n);
    std::iota(idx_.begin(), idx_.end(), 0);
    std::sort(idx_.begin(), idx_.end(),
              [&](int a, int b) { return probs_[a] > probs_[b]; });
    float mass = 0.0f;
    size_t keep = 0;
    while (keep < n && mass < topp_)
      mass += probs_[idx_[keep++]];

    float r = std::uniform_real_distribution<float>(0.0f, mass)(rng_);
    for (size_t i = 0; i < keep; ++i)
      if ((r -= probs_[idx_[i]]) <= 0.0f)
        return idx_[i];
    return idx_[keep - 1];
  }

private:
  float temperature_, topp_;
  std::mt19937 rng_;
  std::vector<float> probs_;
  std::vector<int> idx_;
};

class Generator {
public:
  Generator(Module &module, const Tokenizer &tok, Sampler &sampler, int max_seq_len)
      : module_(module), tok_(tok), sampler_(sampler), max_seq_len_(max_seq_len),
        token_t_(from_blob(&token_, {1}, ScalarType::Long)),
        pos_t_(from_blob(&pos_, {1}, ScalarType::Long)) {}

  // Streams the continuation of `prompt` to stdout (preceded by the prompt
  // itself if `echo`). Returns false on error.
  bool run(const std::string &prompt, bool echo) {
    std::vector<int> prompt_tokens = tok_.encode(prompt, /*bos=*/true);
    if (static_cast<int>(prompt_tokens.size()) >= max_seq_len_) {
      std::cerr << "prompt too long (" << prompt_tokens.size()
                << " tokens, max " << max_seq_len_ - 1 << ")\n";
      return true;
    }

    auto start = std::chrono::steady_clock::now();
    int generated = 0;
    int next = prompt_tokens[0];
    for (pos_ = 0; pos_ < max_seq_len_; ++pos_) {
      token_ = next;
      auto out = module_.forward({EValue(*token_t_), EValue(*pos_t_)});
      if (!out.ok()) {
        std::cerr << "forward failed (error 0x" << std::hex
                  << static_cast<int>(out.error()) << std::dec << ")\n";
        return false;
      }
      const auto &logits = out->at(0).toTensor();

      if (pos_ + 1 < static_cast<int64_t>(prompt_tokens.size())) {
        // Still feeding the prompt: next input is the next prompt token.
        next = prompt_tokens[pos_ + 1];
        if (!echo)
          continue;
      } else {
        next = sampler_.sample(logits.const_data_ptr<float>(), logits.numel());
        // BOS marks the start of a new story in TinyStories, so stop there.
        if (next == Tokenizer::BOS || next == Tokenizer::EOS)
          break;
        ++generated;
      }
      std::cout << tok_.decode(static_cast<int>(token_), next) << std::flush;
    }
    std::cout << "\n";

    double s = std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();
    std::cerr << "[" << prompt_tokens.size() << " prompt + " << generated
              << " generated tokens, " << static_cast<int>((pos_ + 1) / s)
              << " tok/s]\n";
    return true;
  }

private:
  Module &module_;
  const Tokenizer &tok_;
  Sampler &sampler_;
  int max_seq_len_;
  int64_t token_ = 0, pos_ = 0;
  executorch::extension::TensorPtr token_t_, pos_t_;
};

} // namespace

int main(int argc, char **argv) {
  Options opt = parse(argc, argv);

  Tokenizer tokenizer(opt.tokenizer);
  Module module(opt.model, Module::LoadMode::Mmap);
  if (auto err = module.load_forward(); err != executorch::runtime::Error::Ok) {
    std::cerr << "failed to load " << opt.model << " (error 0x" << std::hex
              << static_cast<int>(err) << ")\n";
    return 1;
  }
  Sampler sampler(opt.temperature, opt.topp, opt.seed);
  Generator gen(module, tokenizer, sampler, opt.max_seq_len);

  if (!opt.prompt.empty())
    return gen.run(opt.prompt, /*echo=*/true) ? 0 : 1;

  std::cout << "TinyStories: type the beginning of a story, empty line to quit.\n";
  std::string line;
  while (std::cout << "\n> " << std::flush, std::getline(std::cin, line) && !line.empty()) {
    if (!gen.run(line, /*echo=*/false))
      return 1;
  }
  return 0;
}
