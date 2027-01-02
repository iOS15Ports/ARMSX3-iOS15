#pragma once

#include "Emu/RSX/gcm_enums.h"

#include <array>
#include <compare>
#include <list>
#include <optional>
#include <span>
#include <string>
#include <utility>
#include <vector>

namespace mtl::shader
{
	constexpr u32 fragment_bytes = 4096;

	enum class stage : u8 { vertex, fragment };

	struct alpha_test
	{
		bool enabled = false;
		rsx::comparison_function func = rsx::comparison_function::always;
		u8 reference = 0;
		bool round_output = false;

		auto operator<=>(const alpha_test&) const = default;
	};

	struct state
	{
		stage type;
		u32 vertex_output_mask = 0;
		u32 fragment_control = 0;
		u16 texcoord_2d = 0;
		std::array<rsx::texture_dimension_extended, 16> textures{};
		alpha_test alpha{};

		bool operator==(const state&) const = default;
	};

	struct bindings
	{
		static constexpr u32 constant_buffer = 0;
		static constexpr u32 vertex_buffer = 1;
		static constexpr u32 viewport_buffer = 2;
		static constexpr u32 fragment_remap_buffer = 1;
		std::vector<u32> constant_offsets;
		u16 vertex_inputs = 0;
		u16 varyings = 0;
		u16 texture_samplers = 0;
		u8 fragment_outputs = 0;
		bool indexed_constants = false;
	};

	bool pack_constants(stage type, std::span<const u32> offsets, std::span<const std::byte> source, std::span<u32> output);

	struct translation
	{
		std::string source;
		bindings layout;
		std::string error;
	};

	class program
	{
		struct instruction
		{
			std::array<u32, 4> words;
			u32 offset;

			bool operator==(const instruction&) const = default;
		};

		u64 m_hash = 0;
		state m_state;
		std::vector<instruction> m_code;

	public:
		program(state config, std::span<const u32> words);
		bool operator==(const program&) const = default;
		u64 hash() const { return m_hash; }
		stage type() const { return m_state.type; }
		alpha_test alpha() const { return m_state.alpha; }
		translation translate() const;
	};

	template <typename Resource>
	class function_cache
	{
	public:
		static constexpr usz limit = 64;

		struct entry
		{
			program key;
			bindings layout;
			Resource resource{};
			std::string error;
			u64 id;
		};

		template <typename Compile>
		const entry& get(program key, Compile compile)
		{
			for (auto iter = m_entries.begin(); iter != m_entries.end(); ++iter)
			{
				if (iter->key == key)
				{
					m_entries.splice(m_entries.begin(), m_entries, iter);
					return m_entries.front();
				}
			}

			auto result = key.translate();
			Resource resource{};
			if (result.error.empty())
			{
				resource = compile(key.type(), result.source, result.error);
				if (!resource && result.error.empty())
					result.error = "missing Metal function";
			}

			// Never negative-cache a failed compile: a transient failure would
			// otherwise skip every later draw with this program forever.
			if (!resource)
			{
				m_failed.emplace(entry{std::move(key), std::move(result.layout), std::move(resource), std::move(result.error), ++m_last_id});
				return *m_failed;
			}
			if (m_entries.size() == limit)
				m_entries.pop_back();
			return m_entries.emplace_front(entry{std::move(key), std::move(result.layout), std::move(resource), std::move(result.error), ++m_last_id});
		}

	private:
		std::list<entry> m_entries;
		std::optional<entry> m_failed;
		u64 m_last_id = 0;
	};
}
