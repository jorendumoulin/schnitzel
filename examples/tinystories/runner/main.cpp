// TinyStories / Llama runner on executorch's LLM runner library, with the
// schnitzel custom ops linked in.
//
//   tinystories_llm --model m.pte --tokenizer tokenizer.model [options]
//
// Without --prompt it is interactive: each line starts a new story (the KV
// cache is reset per line). With --prompt it generates once, prints a stats
// summary and, if requested, writes the stats JSON and an ETDump for
// analyze.py / etdump_to_perfetto.py.
#include "kernels/linear_q8.h"

#include <executorch/extension/llm/runner/llm_runner_helper.h>
#include <executorch/extension/llm/runner/stats.h>
#include <executorch/extension/llm/runner/text_llm_runner.h>
#include <executorch/extension/threadpool/threadpool.h>
#ifdef ET_EVENT_TRACER_ENABLED
#include <executorch/devtools/etdump/etdump_flatcc.h>
#endif

#include <cstdio>
#include <fstream>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>

namespace llm = executorch::extension::llm;
using executorch::runtime::Error;

namespace {

struct Options {
  std::string model, tokenizer, prompt, etdump, stats_json;
  float temperature = 0.8f;
  int max_new_tokens = -1;  // -1: until EOS or the context is full
  int threads = 0;          // 0: thread pool default (one per core)
  bool warmup = false;
};

[[noreturn]] void usage(const char* argv0) {
  std::cerr << "usage: " << argv0 << " --model <m.pte> --tokenizer <tokenizer> [options]\n"
            << "  --prompt <text> | --prompt-file <path>   generate once (default: interactive)\n"
            << "  --temperature <f>      0 = greedy (default 0.8)\n"
            << "  --max-new-tokens <n>   default: until EOS / context full\n"
            << "  --threads <n>          thread pool size (default: one per core)\n"
            << "  --warmup               run the prompt once before measuring\n"
            << "  --stats-json <path>    write generation stats (one-shot mode)\n"
            << "  --etdump <path>        write an ETDump (profiling build only)\n";
  std::exit(1);
}

Options parse(int argc, char** argv) {
  Options o;
  for (int i = 1; i < argc; ++i) {
    std::string a = argv[i];
    auto next = [&]() -> std::string {
      if (++i >= argc) usage(argv[0]);
      return argv[i];
    };
    if (a == "--model") o.model = next();
    else if (a == "--tokenizer") o.tokenizer = next();
    else if (a == "--prompt") o.prompt = next();
    else if (a == "--prompt-file") {
      std::ifstream f(next());
      std::stringstream ss;
      ss << f.rdbuf();
      o.prompt = ss.str();
    } else if (a == "--temperature") o.temperature = std::stof(next());
    else if (a == "--max-new-tokens") o.max_new_tokens = std::stoi(next());
    else if (a == "--threads") o.threads = std::stoi(next());
    else if (a == "--warmup") o.warmup = true;
    else if (a == "--stats-json") o.stats_json = next();
    else if (a == "--etdump") o.etdump = next();
    else usage(argv[0]);
  }
  if (o.model.empty() || o.tokenizer.empty()) usage(argv[0]);
  return o;
}

void print_summary(const llm::Stats& s) {
  const double prefill_s = (s.prompt_eval_end_ms - s.inference_start_ms) / 1e3;
  const double decode_s = (s.inference_end_ms - s.prompt_eval_end_ms) / 1e3;
  // The first generated token comes out of the prefill call.
  const long decode_tokens = s.num_generated_tokens > 0 ? s.num_generated_tokens - 1 : 0;
  std::fprintf(stderr,
               "[prefill %lld tokens in %.0f ms (%.0f tok/s) | decode %ld tokens in %.0f ms (%.1f tok/s) | "
               "first token after %ld ms]\n",
               static_cast<long long>(s.num_prompt_tokens), prefill_s * 1e3,
               prefill_s > 0 ? s.num_prompt_tokens / prefill_s : 0.0, decode_tokens, decode_s * 1e3,
               decode_s > 0 ? decode_tokens / decode_s : 0.0, s.first_token_ms - s.inference_start_ms);
}

}  // namespace

int main(int argc, char** argv) {
  Options opt = parse(argc, argv);

  if (opt.threads > 0)
    executorch::extension::threadpool::get_threadpool()->_unsafe_reset_threadpool(opt.threads);
  std::fprintf(stderr, "int8_linear backend: %s, threads: %zu\n", schnitzel::linear_q8_backend_name(),
               executorch::extension::threadpool::get_threadpool()->get_thread_count());

  std::unique_ptr<executorch::runtime::EventTracer> tracer;
#ifdef ET_EVENT_TRACER_ENABLED
  executorch::etdump::ETDumpGen* etdump = nullptr;
  if (!opt.etdump.empty()) {
    auto gen = std::make_unique<executorch::etdump::ETDumpGen>();
    etdump = gen.get();
    tracer = std::move(gen);
  }
#else
  if (!opt.etdump.empty()) {
    std::cerr << "--etdump needs a runtime built with EXECUTORCH_ENABLE_EVENT_TRACER=ON\n";
    return 1;
  }
#endif

  auto runner = llm::create_text_llm_runner(opt.model, llm::load_tokenizer(opt.tokenizer), {},
                                            opt.temperature, std::move(tracer));
  if (!runner || runner->load() != Error::Ok) {
    std::cerr << "failed to load " << opt.model << "\n";
    return 1;
  }

  llm::GenerationConfig config;
  config.temperature = opt.temperature;
  config.max_new_tokens = opt.max_new_tokens;
  config.num_bos = 1;
  // TextLLMRunner prints the tokens and a "PyTorchObserver {json}" report to stdout itself.
  std::string stats_json;
  auto on_stats = [&](const llm::Stats& s) {
    print_summary(s);
    stats_json = llm::stats_to_json_string(s);
  };

  if (opt.prompt.empty()) {
    config.echo = false;
    std::cout << "TinyStories: type the beginning of a story, empty line to quit.\n";
    std::string line;
    while (std::cout << "\n> " << std::flush, std::getline(std::cin, line) && !line.empty()) {
      runner->reset();
      std::cout << line;
      if (runner->generate(line, config, {}, on_stats) != Error::Ok) return 1;
    }
    return 0;
  }

  if (opt.warmup && runner->warmup(opt.prompt, opt.max_new_tokens) != Error::Ok) return 1;
  runner->reset();
  if (runner->generate(opt.prompt, config, {}, on_stats) != Error::Ok) return 1;
  if (!opt.stats_json.empty())
    std::ofstream(opt.stats_json) << stats_json << "\n";
#ifdef ET_EVENT_TRACER_ENABLED
  if (etdump) {
    auto result = etdump->get_etdump_data();
    std::ofstream f(opt.etdump, std::ios::binary);
    f.write(static_cast<const char*>(result.buf), static_cast<std::streamsize>(result.size));
    std::fprintf(stderr, "wrote %s (%zu bytes)\n", opt.etdump.c_str(), result.size);
  }
#endif
  return 0;
}
