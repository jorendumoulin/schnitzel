// Minimal BPE tokenizer for llama2.c's `tokenizer.bin` (Llama 2 sentencepiece
// vocab, 32000 tokens). Ported from karpathy/llama2.c run.c.
//
// File format: int32 max_token_length, then per token:
//   float32 score, int32 len, char[len] piece
#pragma once

#include <cctype>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>

class Tokenizer {
public:
  static constexpr int BOS = 1;
  static constexpr int EOS = 2;

  explicit Tokenizer(const std::string &path) {
    std::ifstream f(path, std::ios::binary);
    if (!f)
      throw std::runtime_error("cannot open tokenizer: " + path);
    int32_t max_len;
    f.read(reinterpret_cast<char *>(&max_len), sizeof(max_len));
    float score;
    int32_t len;
    while (f.read(reinterpret_cast<char *>(&score), sizeof(score))) {
      f.read(reinterpret_cast<char *>(&len), sizeof(len));
      std::string piece(len, '\0');
      f.read(piece.data(), len);
      lookup_.emplace(piece, static_cast<int>(pieces_.size()));
      pieces_.push_back(std::move(piece));
      scores_.push_back(score);
    }
    if (pieces_.empty())
      throw std::runtime_error("empty tokenizer: " + path);
  }

  size_t vocab_size() const { return pieces_.size(); }

  std::vector<int> encode(const std::string &text, bool bos) const {
    std::vector<int> tokens;
    if (bos)
      tokens.push_back(BOS);
    if (text.empty())
      return tokens;

    // sentencepiece adds a dummy prefix space
    tokens.push_back(lookup_.at(" "));

    // Start from individual UTF-8 codepoints, falling back to raw bytes.
    for (size_t i = 0; i < text.size();) {
      size_t n = 1;
      while (i + n < text.size() && n < 4 &&
             (static_cast<unsigned char>(text[i + n]) & 0xC0) == 0x80)
        ++n;
      auto it = lookup_.find(text.substr(i, n));
      if (it != lookup_.end()) {
        tokens.push_back(it->second);
      } else {
        // byte fallback: <0x00>..<0xFF> are tokens 3..258
        for (size_t j = 0; j < n; ++j)
          tokens.push_back(static_cast<unsigned char>(text[i + j]) + 3);
      }
      i += n;
    }

    // Greedily merge the adjacent pair with the highest score.
    size_t first = bos ? 1 : 0;
    while (true) {
      float best_score = -1e10f;
      int best_id = -1;
      size_t best_idx = 0;
      for (size_t i = first; i + 1 < tokens.size(); ++i) {
        auto it = lookup_.find(pieces_[tokens[i]] + pieces_[tokens[i + 1]]);
        if (it != lookup_.end() && scores_[it->second] > best_score) {
          best_score = scores_[it->second];
          best_id = it->second;
          best_idx = i;
        }
      }
      if (best_id < 0)
        break;
      tokens[best_idx] = best_id;
      tokens.erase(tokens.begin() + best_idx + 1);
    }
    return tokens;
  }

  // Text for `token`, given the token that preceded it.
  std::string decode(int prev, int token) const {
    const std::string &piece = pieces_.at(token);
    // sentencepiece strips the leading space right after BOS
    if (prev == BOS && !piece.empty() && piece[0] == ' ')
      return piece.substr(1);
    unsigned int byte;
    if (piece.size() == 6 && std::sscanf(piece.c_str(), "<0x%02X>", &byte) == 1) {
      // Raw byte token. Drop unprintable control bytes, keep whitespace and
      // UTF-8 continuation bytes.
      if (byte < 0x80 && !std::isprint(byte) && !std::isspace(byte))
        return "";
      return std::string(1, static_cast<char>(byte));
    }
    return piece;
  }

private:
  std::vector<std::string> pieces_;
  std::vector<float> scores_;
  std::unordered_map<std::string, int> lookup_;
};
