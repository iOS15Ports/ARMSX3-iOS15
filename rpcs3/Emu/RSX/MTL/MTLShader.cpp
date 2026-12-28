#include "MTLShader.h"
#include "Emu/RSX/Program/RSXFragmentProgram.h"
#include "Emu/RSX/Program/RSXVertexProgram.h"
#include "util/fnv_hash.hpp"

#include <algorithm>
#include <cstring>

namespace mtl::shader
{
	static constexpr bool samples_texture(u32 opcode)
	{
		return opcode == RSX_FP_OPCODE_TEX || opcode == RSX_FP_OPCODE_TXP || opcode == RSX_FP_OPCODE_TXD ||
			opcode == RSX_FP_OPCODE_TXL || opcode == RSX_FP_OPCODE_TXB;
	}

	bool pack_constants(stage type, std::span<const u32> offsets, std::span<const std::byte> source, std::span<u32> output)
	{
		if (output.size() != offsets.size() * 4)
			return false;
		for (u32 offset : offsets)
		{
			if (offset % 16 || u64{offset} + 16 > source.size())
				return false;
			std::memcpy(output.data(), source.data() + offset, 16);
			if (type == stage::fragment)
				for (auto& word : output.first(4)) word = OPDEST::from_be32(word).HEX;
			output = output.subspan(4);
		}
		return true;
	}

	program::program(state config, std::span<const u32> words)
		: m_state(config)
	{
		const bool vertex = config.type == stage::vertex;
		const usz limit = vertex ? rsx::max_vertex_program_instructions * 4 : fragment_bytes / sizeof(u32);
		words = words.first(std::min(words.size(), limit));
		m_state.textures = {};
		u16 coords = 0;
		u64 hash = rpcs3::fnv_seed;
		for (u32 index = 0; index + 4 <= words.size(); index += 4)
		{
			auto& inst = m_code.emplace_back();
			inst.offset = index * 4;
			for (u32 lane = 0; lane < 4; ++lane)
			{
				const u32 word = words[index + lane];
				inst.words[lane] = vertex ? word : OPDEST::from_be32(word).HEX;
				hash = rpcs3::hash64(hash, inst.words[lane]);
			}

			bool end = D3{inst.words[3]}.end;
			if (!vertex)
			{
				const OPDEST dst{inst.words[0]};
				end = dst.end;
				if (samples_texture(dst.opcode | (SRC1{inst.words[2]}.opcode_hi << 6)))
				{
					m_state.textures[dst.tex_num] = config.textures[dst.tex_num];
					hash = rpcs3::hash64(hash, static_cast<u8>(config.textures[dst.tex_num]));
				}
				if (dst.src_attr_reg_num >= 4)
					coords |= 1u << (dst.src_attr_reg_num - 4);
				if (!SRC1{inst.words[2]}.opcode_hi && (SRC0{inst.words[1]}.reg_type == RSX_FP_REGISTER_TYPE_CONSTANT ||
					SRC1{inst.words[2]}.reg_type == RSX_FP_REGISTER_TYPE_CONSTANT || SRC2{inst.words[3]}.reg_type == RSX_FP_REGISTER_TYPE_CONSTANT))
				{
					index += 4;
					if (index + 4 > words.size())
						break;
				}
			}

			if (end)
			{
				m_state.texcoord_2d &= coords;
				const u32 parameters[] = {static_cast<u32>(config.type), config.vertex_output_mask,
					config.fragment_control, m_state.texcoord_2d};
				m_hash = rpcs3::hash64(hash, rpcs3::hash_array(parameters));
				return;
			}
		}
		m_code.clear();
	}

	namespace
	{
		using rsx::assembler::FP_opcode;
		using std::to_string;

		struct operation
		{
			u32 vertex;
			FP_opcode fragment;
			u32 operands;
		};

		constexpr operation operations[] =
		{
			{RSX_VEC_OPCODE_MOV, RSX_FP_OPCODE_MOV, 1},
			{RSX_VEC_OPCODE_MUL, RSX_FP_OPCODE_MUL, 2},
			{RSX_VEC_OPCODE_ADD, RSX_FP_OPCODE_ADD, 2},
			{RSX_VEC_OPCODE_MAD, RSX_FP_OPCODE_MAD, 3},
			{RSX_VEC_OPCODE_DP3, RSX_FP_OPCODE_DP3, 2},
			{RSX_VEC_OPCODE_DP4, RSX_FP_OPCODE_DP4, 2},
			{RSX_VEC_OPCODE_MIN, RSX_FP_OPCODE_MIN, 2},
			{RSX_VEC_OPCODE_MAX, RSX_FP_OPCODE_MAX, 2},
			{RSX_VEC_OPCODE_FRC, RSX_FP_OPCODE_FRC, 1},
			{RSX_VEC_OPCODE_FLR, RSX_FP_OPCODE_FLR, 1},
			{0xff, RSX_FP_OPCODE_TEX, 1},
			{0xff, RSX_FP_OPCODE_TXP, 1},
			{0xff, RSX_FP_OPCODE_TXD, 3},
			{0xff, RSX_FP_OPCODE_TXL, 2},
			{0xff, RSX_FP_OPCODE_TXB, 2},
		};

		using operands = std::array<std::string, 3>;
		using shuffle = std::array<u32, 4>;

		struct texture_type
		{
			const char* suffix;
			const char* lanes;
			u32 mask;
		};

		constexpr texture_type sampling_type(rsx::texture_dimension_extended dimension)
		{
			using enum rsx::texture_dimension_extended;
			switch (dimension)
			{
			case texture_dimension_2d: return {"2d", ".xy", 3};
			case texture_dimension_cubemap: return {"cube", ".xyz", 7};
			case texture_dimension_3d: return {"3d", ".xyz", 7};
			default: return {};
			}
		}

		std::string expression(FP_opcode opcode, const operands& src, u32 unit = 0, texture_type texture = {})
		{
			switch (opcode)
			{
			case RSX_FP_OPCODE_MOV: return src[0];
			case RSX_FP_OPCODE_MUL: return "(" + src[0] + " * " + src[1] + ")";
			case RSX_FP_OPCODE_ADD: return "(" + src[0] + " + " + src[1] + ")";
			case RSX_FP_OPCODE_MAD: return "fma(" + src[0] + ", " + src[1] + ", " + src[2] + ")";
			case RSX_FP_OPCODE_DP3: return "float4(dot((" + src[0] + ").xyz, (" + src[1] + ").xyz))";
			case RSX_FP_OPCODE_DP4: return "float4(dot(" + src[0] + ", " + src[1] + "))";
			case RSX_FP_OPCODE_MIN: return "min(" + src[0] + ", " + src[1] + ")";
			case RSX_FP_OPCODE_MAX: return "max(" + src[0] + ", " + src[1] + ")";
			case RSX_FP_OPCODE_FRC: return "fract(" + src[0] + ")";
			case RSX_FP_OPCODE_FLR: return "floor(" + src[0] + ")";
			case RSX_FP_OPCODE_TEX:
			case RSX_FP_OPCODE_TXP:
			case RSX_FP_OPCODE_TXD:
			case RSX_FP_OPCODE_TXL:
			case RSX_FP_OPCODE_TXB:
			{
				std::string coords = "(" + src[0] + ")" + texture.lanes;
				if (opcode == RSX_FP_OPCODE_TXP) coords += " / (" + src[0] + ").w";
				if (opcode == RSX_FP_OPCODE_TXD)
					coords += std::string(", gradient") + texture.suffix + "((" + src[1] + ")" + texture.lanes + ", (" + src[2] + ")" + texture.lanes + ")";
				if (opcode == RSX_FP_OPCODE_TXL) coords += ", level((" + src[1] + ").x)";
				if (opcode == RSX_FP_OPCODE_TXB) coords += ", bias((" + src[1] + ").x)";
				const auto slot = to_string(unit);
				return "rsx_remap(tex" + slot + ".sample(samp" + slot + ", " + coords + "), remaps[" + slot + "])";
			}
			default: return {};
			}
		}

		u32 read_mask(FP_opcode opcode, u32 mask, const shuffle& swizzle, u32 operand = 0, u32 coord_mask = 0)
		{
			if (opcode == RSX_FP_OPCODE_DP3) mask = 7;
			if (opcode == RSX_FP_OPCODE_DP4) mask = 15;
			if (samples_texture(opcode)) mask = coord_mask | (opcode == RSX_FP_OPCODE_TXP ? 8 : 0);
			if (operand && (opcode == RSX_FP_OPCODE_TXL || opcode == RSX_FP_OPCODE_TXB)) mask = 1;
			u32 result = 0;
			for (u32 lane = 0; lane < 4; ++lane)
				if (mask & (1u << lane)) result |= 1u << swizzle[lane];
			return result;
		}

		std::string modify(std::string value, const shuffle& swizzle, bool absolute, bool negate)
		{
			if (swizzle != shuffle{0, 1, 2, 3})
			{
				value += '.';
				for (u32 lane : swizzle) value += "xyzw"[lane];
			}
			if (absolute) value = "fabs(" + value + ")";
			if (negate) value = "(-" + value + ")";
			return value;
		}

		struct emitter
		{
			bindings layout;
			std::string body;
			std::array<u8, rsx::assembler::FP::constants::register_file_max_len / 16> written{};
			u32 position = 0;

			std::string constant(u32 offset)
			{
				auto& offsets = layout.constant_offsets;
				const auto iter = std::find(offsets.begin(), offsets.end(), offset);
				const auto slot = iter - offsets.begin();
				if (iter == offsets.end()) offsets.push_back(offset);
				return "constants[" + to_string(slot) + "]";
			}

			void write(u32 reg, u32 mask, std::string value, bool output = false)
			{
				std::string name;
				if (output)
				{
					name = reg ? "result.v" + to_string(reg) : "result.position";
					if (!reg) position |= mask;
					else layout.varyings |= 1u << reg;
				}
				else
				{
					name = "r" + to_string(reg);
					if (!written[reg]) body += "    float4 " + name + " = float4(0.0f);\n";
					written[reg] |= mask;
				}
				if (mask != 15)
				{
					std::string suffix = ".";
					for (u32 lane = 0; lane < 4; ++lane)
						if (mask & (1u << lane)) suffix += "xyzw"[lane];
					name += suffix;
					value = "(" + value + ")" + suffix;
				}
				body += "    " + name + " = " + value + ";\n";
			}

			std::string vertex(const std::array<u32, 4>& words, const state& config)
			{
				const D0 control{words[0]};
				const D1 inst{words[1]};
				const D2 data{words[2]};
				const D3 dst{words[3]};
				if (inst.sca_opcode != RSX_SCA_OPCODE_NOP) return "scalar opcode " + to_string(inst.sca_opcode);
				if (inst.vec_opcode == RSX_VEC_OPCODE_NOP) return {};
				const auto op = std::find_if(std::begin(operations), std::end(operations), [&](auto item) { return item.vertex == inst.vec_opcode; });
				if (op == std::end(operations)) return "vector opcode " + to_string(inst.vec_opcode);
				if (control.cond != 7 || control.cond_update_enable_0 || control.cond_update_enable_1 || control.index_input || dst.index_const)
					return "conditional or indexed VP";

				const u32 mask = dst.vec_writemask_x | (dst.vec_writemask_y << 1) | (dst.vec_writemask_z << 2) | (dst.vec_writemask_w << 3);
				const bool output = control.vec_result && dst.dst != 31;
				const bool temp = control.dst_tmp != 63;
				if (!mask || (!output && !temp) || (temp && control.dst_tmp >= 32)) return "invalid VP destination";
				u32 varying = 0;
				if (output && dst.dst)
				{
					u32 enabled = 0;
					if (dst.dst == 1 || dst.dst == 2)
					{
						varying = dst.dst;
						enabled = CELL_GCM_ATTRIB_OUTPUT_MASK_FRONTDIFFUSE << (dst.dst - 1);
					}
					else if (dst.dst >= 7 && dst.dst <= 15)
					{
						varying = dst.dst - 3;
						enabled = dst.dst == 15 ? CELL_GCM_ATTRIB_OUTPUT_MASK_TEX8 : CELL_GCM_ATTRIB_OUTPUT_MASK_TEX0 << (dst.dst - 7);
					}
					if (!(config.vertex_output_mask & enabled)) return "unsupported or disabled VP output";
				}

				SRC sources[3]{};
				sources[0].src0h = inst.src0h;
				sources[0].src0l = data.src0l;
				sources[1].src1 = data.src1;
				sources[2].src2h = data.src2h;
				sources[2].src2l = dst.src2l;
				if (!sources[0].reg_type || !sources[1].reg_type || !sources[2].reg_type) return "invalid VP source";
				const u32 absolute[] = {control.src0_abs, control.src1_abs, control.src2_abs};
				operands args;
				for (u32 arg = 0; arg < op->operands; ++arg)
				{
					const u32 index = inst.vec_opcode == RSX_VEC_OPCODE_ADD && arg == 1 ? 2 : arg;
					const auto src = sources[index];
					const shuffle swizzle{src.swz_x, src.swz_y, src.swz_z, src.swz_w};
					switch (src.reg_type)
					{
					case RSX_VP_REGISTER_TYPE_TEMP:
						if (src.tmp_src >= 32 || (read_mask(op->fragment, mask, swizzle) & ~written[src.tmp_src])) return "undefined VP temporary";
						args[arg] = "r" + to_string(src.tmp_src);
						break;
					case RSX_VP_REGISTER_TYPE_INPUT:
						layout.vertex_inputs |= 1u << inst.input_src;
						args[arg] = "attrs.a" + to_string(inst.input_src);
						break;
					case RSX_VP_REGISTER_TYPE_CONSTANT:
						if (inst.const_src >= 468) return "VP constant out of range";
						args[arg] = constant(inst.const_src * 16);
						break;
					}
					args[arg] = modify(args[arg], swizzle, absolute[index], src.neg);
				}
				auto value = expression(op->fragment, args);
				if (control.staturate) value = "saturate(" + value + ")";
				if (temp) write(control.dst_tmp, mask, value);
				if (output) write(varying, mask, temp ? "r" + to_string(control.dst_tmp) : value, true);
				return {};
			}

			std::string fragment(const std::array<u32, 4>& words, u32 offset, const state& config)
			{
				const OPDEST dst{words[0]};
				const SRC0 first{words[1]};
				const SRC1 second{words[2]};
				const SRC2 third{words[3]};
				const u32 opcode = dst.opcode | (second.opcode_hi << 6);
				if (opcode == RSX_FP_OPCODE_NOP) return {};
				const auto op = std::find_if(std::begin(operations), std::end(operations), [&](auto item) { return item.fragment == opcode; });
				if (op == std::end(operations)) return "fragment opcode " + to_string(opcode);
				if (!first.exec_if_lt || !first.exec_if_eq || !first.exec_if_gr || dst.set_cond || dst.no_dest ||
					dst.exp_tex || second.scale || second.src0_prec_mod || second.src1_prec_mod || second.src2_prec_mod ||
					third.use_index_reg || third.perspective_corr)
					return "conditional, indexed or modified FP";
				const bool half = !(config.fragment_control & CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS);
				if (!dst.write_mask || dst.dest_reg >= written.size() || dst.fp16 != half || (dst.prec && !(half && dst.prec == RSX_FP_PRECISION_HALF)))
					return "unsupported FP destination or precision";
				const auto texture = sampling_type(config.textures[dst.tex_num]);
				if (samples_texture(opcode))
				{
					if (!texture.suffix) return "unsupported texture unit " + to_string(dst.tex_num);
					layout.texture_samplers |= 1u << dst.tex_num;
				}

				const u32 absolute[] = {first.abs, second.abs, third.abs};
				operands args;
				for (u32 arg = 0; arg < op->operands; ++arg)
				{
					const SRC_Common src{words[arg + 1]};
					const shuffle swizzle{src.swizzle_x, src.swizzle_y, src.swizzle_z, src.swizzle_w};
					const u32 lanes = read_mask(op->fragment, dst.write_mask, swizzle, arg, texture.mask);
					switch (src.reg_type)
					{
					case RSX_FP_REGISTER_TYPE_TEMP:
						if (src.tmp_reg_index >= written.size() || src.fp16 != half || (lanes & ~written[src.tmp_reg_index]))
							return "mixed width or undefined FP temporary";
						args[arg] = "r" + to_string(src.tmp_reg_index);
						break;
					case RSX_FP_REGISTER_TYPE_INPUT:
					{
						const u32 attr = dst.src_attr_reg_num;
						if (attr == 1 || attr == 2)
							args[arg] = "saturate(values.v" + to_string(attr) + ")";
						else if (attr >= 4 && attr <= 12 && (!(config.texcoord_2d & (1u << (attr - 4))) || !(lanes & 12)))
							args[arg] = "values.v" + to_string(attr);
						else return "unsupported FP input";
						layout.varyings |= 1u << attr;
						break;
					}
					case RSX_FP_REGISTER_TYPE_CONSTANT: args[arg] = constant(offset + 16); break;
					default: return "invalid FP source";
					}
					args[arg] = modify(args[arg], swizzle, absolute[arg], src.neg);
				}
				auto value = expression(op->fragment, args, dst.tex_num, texture);
				if (dst.saturate) value = "saturate(" + value + ")";
				if (half) value = "float4(half4(" + value + "))";
				write(dst.dest_reg, dst.write_mask, value);
				return {};
			}

			std::string source(const state& config) const
			{
				const bool vertex = config.type == stage::vertex;
				std::string code = "#include <metal_stdlib>\nusing namespace metal;\n";
				std::string parameters;
				if (layout.vertex_inputs)
				{
					code += "struct Attributes {\n";
					for (u32 index = 0; index < 16; ++index)
						if (layout.vertex_inputs & (1u << index))
							code += "    float4 a" + to_string(index) + " [[attribute(" + to_string(index) + ")]];\n";
					code += "};\n";
					parameters = "Attributes attrs [[stage_in]]";
				}
				std::string init;
				if (vertex || layout.varyings)
				{
					code += "struct Varyings {\n";
					if (vertex) code += "    float4 position [[position]];\n";
					for (u32 index = 0; index < 16; ++index)
					{
						if (!(layout.varyings & (1u << index))) continue;
						const auto name = "v" + to_string(index);
						code += "    float4 " + name + " [[user(" + name + ")]];\n";
						if (vertex) init += "    result." + name + " = float4(0.0f, 0.0f, 0.0f, 1.0f);\n";
					}
					code += "};\n";
					if (!vertex) parameters = "Varyings values [[stage_in]]";
				}
				if (!layout.constant_offsets.empty())
				{
					if (!parameters.empty()) parameters += ", ";
					parameters += "constant float4* constants [[buffer(" + to_string(bindings::constant_buffer) + ")]]";
				}
				if (layout.texture_samplers)
				{
					code += R"msl(inline float4 rsx_remap(float4 texel, uchar4 channels)
{
    if (all(channels == uchar4(0, 1, 2, 3))) return texel;
    const float lanes[6] = {texel.r, texel.g, texel.b, texel.a, 0.0f, 1.0f};
    return float4(lanes[channels.x], lanes[channels.y], lanes[channels.z], lanes[channels.w]);
}
)msl";
					if (!parameters.empty()) parameters += ", ";
					parameters += "constant uchar4* remaps [[buffer(" + to_string(bindings::fragment_remap_buffer) + ")]]";
				}
				for (u32 index = 0; index < config.textures.size(); ++index)
				{
					if (!(layout.texture_samplers & (1u << index))) continue;
					const auto slot = to_string(index);
					if (!parameters.empty()) parameters += ", ";
					parameters += std::string("texture") + sampling_type(config.textures[index]).suffix + "<float> tex" + slot +
						" [[texture(" + slot + ")]], sampler samp" + slot + " [[sampler(" + slot + ")]]";
				}
				if (vertex)
				{
					if (!parameters.empty()) parameters += ", ";
					parameters += "constant float4x4& viewport [[buffer(" + to_string(bindings::viewport_buffer) + ")]]";
					return code + "vertex Varyings rsx_vertex(" + parameters + ")\n{\n    Varyings result;\n" + init + body +
						"    result.position = result.position * viewport;\n    return result;\n}\n";
				}
				return code + "struct Colors { float4 color [[color(0)]]; };\nfragment Colors rsx_fragment(" + parameters + ")\n{\n" + body + "    return Colors{r0};\n}\n";
			}
		};
	}

	translation program::translate() const
	{
		if (m_code.empty()) return {{}, {}, "truncated or unterminated program"};
		const bool vertex = type() == stage::vertex;
		if (!vertex && (m_state.fragment_control & ~CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS))
			return {{}, {}, "unsupported fragment control"};

		emitter output;
		for (const auto& inst : m_code)
		{
			auto error = vertex ? output.vertex(inst.words, m_state) : output.fragment(inst.words, inst.offset, m_state);
			if (!error.empty()) return {{}, {}, error + " at byte " + std::to_string(inst.offset)};
		}
		if (vertex && output.position != 15) return {{}, {}, "incomplete position"};
		if (!vertex && output.written[0] != 15) return {{}, {}, "incomplete color 0"};
		output.layout.fragment_outputs = vertex ? 0 : 1;
		return {output.source(m_state), std::move(output.layout), {}};
	}
}
