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
					config.fragment_control, m_state.texcoord_2d, config.alpha.enabled, static_cast<u32>(config.alpha.func),
					config.alpha.reference, config.alpha.round_output};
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
		constexpr u32 vertex_constants = 468;
		constexpr const char* comparisons[] = {"", " < ", " == ", " <= ", " > ", " != ", " >= "};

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
			{RSX_VEC_OPCODE_DST, RSX_FP_OPCODE_DST, 2},
			{RSX_VEC_OPCODE_MIN, RSX_FP_OPCODE_MIN, 2},
			{RSX_VEC_OPCODE_MAX, RSX_FP_OPCODE_MAX, 2},
			{RSX_VEC_OPCODE_SLT, RSX_FP_OPCODE_SLT, 2},
			{RSX_VEC_OPCODE_SGE, RSX_FP_OPCODE_SGE, 2},
			{RSX_VEC_OPCODE_SLE, RSX_FP_OPCODE_SLE, 2},
			{RSX_VEC_OPCODE_SGT, RSX_FP_OPCODE_SGT, 2},
			{RSX_VEC_OPCODE_SEQ, RSX_FP_OPCODE_SEQ, 2},
			{RSX_VEC_OPCODE_SNE, RSX_FP_OPCODE_SNE, 2},
			{RSX_VEC_OPCODE_STR, RSX_FP_OPCODE_STR, 0},
			{RSX_VEC_OPCODE_SFL, RSX_FP_OPCODE_SFL, 0},
			{RSX_VEC_OPCODE_FRC, RSX_FP_OPCODE_FRC, 1},
			{RSX_VEC_OPCODE_FLR, RSX_FP_OPCODE_FLR, 1},
			{0xff, RSX_FP_OPCODE_DP2, 2},
			{0xff, RSX_FP_OPCODE_DP2A, 3},
			{0xff, RSX_FP_OPCODE_LRP, 3},
			{0xff, RSX_FP_OPCODE_DIV, 2},
			{0xff, RSX_FP_OPCODE_RCP, 1},
			{0xff, RSX_FP_OPCODE_RSQ, 1},
			{0xff, RSX_FP_OPCODE_EX2, 1},
			{0xff, RSX_FP_OPCODE_LG2, 1},
			{0xff, RSX_FP_OPCODE_SIN, 1},
			{0xff, RSX_FP_OPCODE_COS, 1},
			{0xff, RSX_FP_OPCODE_PK2, 1},
			{0xff, RSX_FP_OPCODE_UP2, 1},
			{0xff, RSX_FP_OPCODE_DDX, 1},
			{0xff, RSX_FP_OPCODE_DDY, 1},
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
			case RSX_FP_OPCODE_DP2: return "float4(dot((" + src[0] + ").xy, (" + src[1] + ").xy))";
			case RSX_FP_OPCODE_DP2A: return "float4(dot((" + src[0] + ").xy, (" + src[1] + ").xy) + (" + src[2] + ").x)";
			case RSX_FP_OPCODE_DP3: return "float4(dot((" + src[0] + ").xyz, (" + src[1] + ").xyz))";
			case RSX_FP_OPCODE_DP4: return "float4(dot(" + src[0] + ", " + src[1] + "))";
			case RSX_FP_OPCODE_DST: return "float4(1.0f, (" + src[0] + ").y * (" + src[1] + ").y, (" + src[0] + ").z, (" + src[1] + ").w)";
			case RSX_FP_OPCODE_MIN: return "min(" + src[0] + ", " + src[1] + ")";
			case RSX_FP_OPCODE_MAX: return "max(" + src[0] + ", " + src[1] + ")";
			case RSX_FP_OPCODE_SLT:
			case RSX_FP_OPCODE_SGE:
			case RSX_FP_OPCODE_SLE:
			case RSX_FP_OPCODE_SGT:
			case RSX_FP_OPCODE_SNE:
			case RSX_FP_OPCODE_SEQ:
			{
				constexpr const char* compare[] = {" < ", " >= ", " <= ", " > ", " != ", " == "};
				return "select(float4(0.0f), float4(1.0f), " + src[0] + compare[opcode - RSX_FP_OPCODE_SLT] + src[1] + ")";
			}
			case RSX_FP_OPCODE_STR: return "float4(1.0f)";
			case RSX_FP_OPCODE_SFL: return "float4(0.0f)";
			case RSX_FP_OPCODE_FRC: return "fract(" + src[0] + ")";
			case RSX_FP_OPCODE_FLR: return "floor(" + src[0] + ")";
			case RSX_FP_OPCODE_LRP: return "mix(" + src[2] + ", " + src[1] + ", " + src[0] + ")";
			case RSX_FP_OPCODE_DIV: return "(" + src[0] + " / (" + src[1] + ").x)";
			case RSX_FP_OPCODE_RCP: return "float4(1.0f / (" + src[0] + ").x)";
			case RSX_FP_OPCODE_RSQ: return "float4(rsqrt(fabs((" + src[0] + ").x)))";
			case RSX_FP_OPCODE_EX2: return "float4(exp2((" + src[0] + ").x))";
			case RSX_FP_OPCODE_LG2: return "float4(log2((" + src[0] + ").x))";
			case RSX_FP_OPCODE_SIN: return "float4(sin((" + src[0] + ").x))";
			case RSX_FP_OPCODE_COS: return "float4(cos((" + src[0] + ").x))";
			case RSX_FP_OPCODE_PK2: return "float4(as_type<float>(half2((" + src[0] + ").xy)))";
			case RSX_FP_OPCODE_UP2: return "float4(as_type<half2>((" + src[0] + ").x).xyxy)";
			case RSX_FP_OPCODE_DDX: return "dfdx(" + src[0] + ")";
			case RSX_FP_OPCODE_DDY: return "dfdy(" + src[0] + ")";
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
			if (opcode == RSX_FP_OPCODE_DST) mask &= operand ? 10 : 6;
			if (opcode == RSX_FP_OPCODE_DP2 || opcode == RSX_FP_OPCODE_DP2A || opcode == RSX_FP_OPCODE_PK2) mask = operand == 2 ? 1 : 3;
			if (opcode == RSX_FP_OPCODE_DP3) mask = 7;
			if (opcode == RSX_FP_OPCODE_DP4) mask = 15;
			if ((opcode >= RSX_FP_OPCODE_RCP && opcode <= RSX_FP_OPCODE_LG2) || opcode == RSX_FP_OPCODE_SIN || opcode == RSX_FP_OPCODE_COS ||
				opcode == RSX_FP_OPCODE_UP2 || (opcode == RSX_FP_OPCODE_DIV && operand)) mask = 1;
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
			static constexpr u32 half_base = rsx::assembler::FP::constants::register_file_max_len / 16;
			static constexpr u32 cc_base = half_base * 2;
			static constexpr u32 addr_base = cc_base + 2;
			using masks = std::array<u8, addr_base + 2>;
			struct branch
			{
				u32 alternative, end;
				masks other_path;
				bool loop = false;
			};

			bindings layout;
			std::string declarations, body;
			masks written{}, declared{};
			std::vector<branch> branches;
			masks loop_entry{};
			u32 iterations = 0;
			bool kill = false;
			bool indexed = false;
			std::array<u8, 13> outputs{};

			static std::string temp_name(u32 reg)
			{
				if (reg >= addr_base) return "a" + to_string(reg - addr_base);
				if (reg >= cc_base) return "cc" + to_string(reg - cc_base);
				if (reg >= half_base) return "h" + to_string(reg - half_base);
				return "r" + to_string(reg);
			}

			static std::string output_name(u32 reg)
			{
				return reg ? "result.v" + to_string(reg) : "result.position";
			}

			void invalidate_aliases(u32 reg, u32 mask)
			{
				for (u32 lane = 0; lane < 4; ++lane)
				{
					if (!(mask & (1u << lane))) continue;
					if (reg < half_base / 2)
						written[half_base + reg * 2 + lane / 2] &= ~(3u << (lane % 2 * 2));
					else if (reg >= half_base && reg < cc_base)
						written[(reg - half_base) / 2] &= ~(1u << (reg % 2 * 2 + lane / 2));
				}
			}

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
					name = output_name(reg);
					outputs[reg] |= mask;
					if (reg) layout.varyings |= 1u << reg;
				}
				else
				{
					name = temp_name(reg);
					if (!declared[reg]) declarations += "    float4 " + name + " = float4(0.0f);\n";
					declared[reg] = 1;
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
				const bool scalar = inst.sca_opcode != RSX_SCA_OPCODE_NOP;
				if (scalar && inst.vec_opcode != RSX_VEC_OPCODE_NOP) return "dual-issue VP";
				if (!scalar && inst.vec_opcode == RSX_VEC_OPCODE_NOP) return dst.index_const ? "indexed VP NOP" : "";
				const auto op = std::find_if(std::begin(operations), std::end(operations), [&](auto item) { return item.vertex == inst.vec_opcode; });
				const bool homogeneous = inst.vec_opcode == RSX_VEC_OPCODE_DPH;
				const bool sign = inst.vec_opcode == RSX_VEC_OPCODE_SSG;
				const bool address = inst.vec_opcode == RSX_VEC_OPCODE_ARL;
				if (!scalar && !homogeneous && !sign && !address && op == std::end(operations)) return "vector opcode " + to_string(inst.vec_opcode);
				const bool update_cc = control.cond_update_enable_0 || control.cond_update_enable_1;
				const bool predicated = control.cond != 7;
				if (control.index_input || (predicated && (!control.cond_test_enable || !control.cond || scalar || address || update_cc)))
					return "unsupported VP addressing or predicate";

				const u32 mask = scalar ? dst.sca_writemask_x | (dst.sca_writemask_y << 1) | (dst.sca_writemask_z << 2) | (dst.sca_writemask_w << 3)
					: dst.vec_writemask_x | (dst.vec_writemask_y << 1) | (dst.vec_writemask_z << 2) | (dst.vec_writemask_w << 3);
				const bool output = control.vec_result != scalar && dst.dst != 31;
				const u32 reg = scalar ? dst.sca_dst_tmp : control.dst_tmp;
				const bool temp = reg != 63;
				if (!mask || (!output && !temp && !update_cc) || (temp && (reg >= 32 || ((scalar || predicated) && output))) ||
					(address && (reg > 1 || output || control.staturate)) || (update_cc && (scalar || address || temp || control.vec_result || dst.dst != 31)))
					return "invalid VP destination";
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
				if ((!scalar && (!sources[0].reg_type || !sources[1].reg_type)) || !sources[2].reg_type) return "invalid VP source";
				const u32 absolute[] = {control.src0_abs, control.src1_abs, control.src2_abs};
				operands args;
				bool used_index = false;
				const u32 count = scalar || sign || address ? 1 : homogeneous ? 2 : op->operands;
				for (u32 arg = 0; arg < count; ++arg)
				{
					const u32 index = scalar || (inst.vec_opcode == RSX_VEC_OPCODE_ADD && arg == 1) ? 2 : arg;
					const auto src = sources[index];
					const shuffle swizzle{src.swz_x, src.swz_y, src.swz_z, src.swz_w};
					const u32 lanes = scalar ? 1u << src.swz_x : homogeneous ? read_mask(arg ? RSX_FP_OPCODE_DP4 : RSX_FP_OPCODE_DP3, mask, swizzle)
						: read_mask(sign || address ? RSX_FP_OPCODE_MOV : op->fragment, mask, swizzle, arg);
					switch (src.reg_type)
					{
					case RSX_VP_REGISTER_TYPE_TEMP:
						if (src.tmp_src >= 32 || (lanes & ~written[src.tmp_src]) || !declared[src.tmp_src]) return "undefined VP temporary";
						args[arg] = "r" + to_string(src.tmp_src);
						break;
					case RSX_VP_REGISTER_TYPE_INPUT:
						layout.vertex_inputs |= 1u << inst.input_src;
						args[arg] = "attrs.a" + to_string(inst.input_src);
						break;
					case RSX_VP_REGISTER_TYPE_CONSTANT:
						if (dst.index_const)
						{
							const u32 addr = addr_base + control.addr_reg_sel_1;
							if (!(written[addr] & (1u << control.addr_swz))) return "undefined VP address";
							used_index = true;
							args[arg] = "rsx_indexed(constants, " + temp_name(addr) + "." + "xyzw"[control.addr_swz] + ", " + to_string(inst.const_src) + "u)";
						}
						else
						{
							if (inst.const_src >= vertex_constants) return "VP constant out of range";
							args[arg] = constant(inst.const_src * 16);
						}
						break;
					}
					args[arg] = modify(args[arg], swizzle, absolute[index], src.neg);
				}
				if (dst.index_const && !used_index) return "indexed VP without constant";
				if (address)
				{
					written[addr_base + reg] = 0;
					write(addr_base + reg, mask, "trunc(" + args[0] + ")");
					return {};
				}
				std::string value;
				if (scalar)
				{
					const auto source = "(" + args[0] + ").x";
					switch (inst.sca_opcode)
					{
					case RSX_SCA_OPCODE_MOV: value = source; break;
					case RSX_SCA_OPCODE_RCP: value = "1.0f / " + source; break;
					case RSX_SCA_OPCODE_RSQ: value = "rsqrt(max(" + source + ", 1e-10f))"; break;
					case RSX_SCA_OPCODE_EX2: value = "exp2(" + source + ")"; break;
					case RSX_SCA_OPCODE_LG2: value = "log2(max(" + source + ", 1e-10f))"; break;
					case RSX_SCA_OPCODE_SIN: value = "sin(" + source + ")"; break;
					case RSX_SCA_OPCODE_COS: value = "cos(" + source + ")"; break;
					default: return "scalar opcode " + to_string(inst.sca_opcode);
					}
					value = "float4(" + value + ")";
				}
				else if (homogeneous) value = "float4(dot(float4((" + args[0] + ").xyz, 1.0f), " + args[1] + "))";
				else if (sign) value = "sign(" + args[0] + ")";
				else value = expression(op->fragment, args);
				if (control.staturate) value = "saturate(" + value + ")";
				if (predicated)
				{
					const shuffle swizzle{control.mask_x, control.mask_y, control.mask_z, control.mask_w};
					const auto predicate = condition(control.cond, control.cond_reg_sel_1, swizzle, mask, false);
					if (predicate.empty() || (mask & ~(temp ? written[reg] : outputs[varying]))) return "undefined VP predicate or destination";
					value = "select(" + (temp ? temp_name(reg) : output_name(varying)) + ", " + value + ", " + predicate + ")";
				}
				if (update_cc) write(cc_base + control.cond_reg_sel_1, mask, value);
				if (temp) write(reg, mask, value);
				if (output) write(varying, mask, temp ? temp_name(reg) : value, true);
				return {};
			}

			bool enter_instruction(u32 word)
			{
				while (!branches.empty())
				{
					auto& block = branches.back();
					if (word < block.alternative) break;
					if (word > block.alternative) return false;
					if (word != block.end)
					{
						body += "    } else {\n";
						block.alternative = block.end;
						written.swap(block.other_path);
						break;
					}
					body += "    }\n";
					for (usz index = 0; index < written.size(); ++index)
					{
						if (block.loop && (loop_entry[index] & ~written[index])) return false;
						written[index] &= block.other_path[index];
					}
					branches.pop_back();
				}
				return true;
			}

			std::string condition(u32 test, u32 index, const shuffle& swizzle, u32 mask, bool flow) const
			{
				if (test == 7) return "true";
				if (!test) return "false";
				const u32 reg = cc_base + index;
				if (read_mask(RSX_FP_OPCODE_MOV, flow ? 15 : mask, swizzle) & ~written[reg]) return {};
				const auto result = modify(temp_name(reg), swizzle, false, false) + comparisons[test] + "float4(0.0f)";
				return flow ? "any(" + result + ")" : result;
			}

			std::string fragment(const std::array<u32, 4>& words, u32 offset, const state& config)
			{
				if (!enter_instruction(offset / 4)) return "branch into FP literal or unsafe loop back edge";
				const OPDEST dst{words[0]};
				const SRC0 first{words[1]};
				const SRC1 second{words[2]};
				const SRC2 third{words[3]};
				const u32 opcode = dst.opcode | (second.opcode_hi << 6);
				if (opcode == RSX_FP_OPCODE_NOP) return {};
				const bool loop = opcode == RSX_FP_OPCODE_LOOP || opcode == RSX_FP_OPCODE_REP;
				const bool flow = loop || opcode == RSX_FP_OPCODE_BRK || opcode == RSX_FP_OPCODE_IFE || opcode == RSX_FP_OPCODE_KIL;
				const u32 test = first.exec_if_lt | (first.exec_if_eq << 1) | (first.exec_if_gr << 2);
				const shuffle channels{first.cond_swizzle_x, first.cond_swizzle_y, first.cond_swizzle_z, first.cond_swizzle_w};
				const auto predicate = condition(test, first.cond_reg_index, channels, dst.write_mask, flow);
				if (predicate.empty()) return "undefined FP condition";
				if (flow)
				{
					if (!dst.no_dest || dst.set_cond || dst.exp_tex || dst.saturate || dst.prec) return "modified FP flow";
					if (opcode == RSX_FP_OPCODE_KIL)
					{
						if (!kill) declarations += "    bool killed = false;\n";
						kill = true;
						body += "    killed = killed || " + predicate + ";\n";
						return {};
					}
					const auto active = std::find_if(branches.rbegin(), branches.rend(), [](const branch& block) { return block.loop; });
					if (opcode == RSX_FP_OPCODE_BRK)
					{
						if (active == branches.rend() || second.else_offset || third.end_offset) return "invalid FP break";
						if (predicate != "false")
						{
							for (usz index = 0; index < written.size(); ++index) active->other_path[index] &= written[index];
							body += "    if (" + predicate + ") break;\n";
						}
						return {};
					}
					const u32 end = third.end_offset, alternative = loop ? end : second.else_offset;
					if (branches.size() >= 8 || (alternative | end) % 4 || alternative <= offset / 4 + 4 || alternative > end ||
						end >= fragment_bytes / 4 || (!branches.empty() && end > branches.back().alternative)) return "invalid FP branch";
					if (loop)
					{
						const u32 count = second.rep_count;
						if (active != branches.rend() || iterations + count > 64 || (second.HEX & 0x78040003u)) return "unsupported FP loop";
						iterations += count;
						loop_entry = count > 1 ? written : masks{};
						branches.push_back({end, end, written, true});
						if (predicate == "true" && count) branches.back().other_path.fill(15);
						body += "    if (" + predicate + ") for (uint iteration = 0u; iteration < " + to_string(count) + "u; ++iteration) {\n";
						return {};
					}
					branches.push_back({alternative, end, written});
					body += "    if (" + predicate + ") {\n";
					return {};
				}
				const auto op = std::find_if(std::begin(operations), std::end(operations), [&](auto item) { return item.fragment == opcode; });
				if (op == std::end(operations)) return "fragment opcode " + to_string(opcode);
				if (!branches.empty() && (opcode == RSX_FP_OPCODE_DDX || opcode == RSX_FP_OPCODE_DDY || opcode == RSX_FP_OPCODE_TEX ||
					opcode == RSX_FP_OPCODE_TXP || opcode == RSX_FP_OPCODE_TXB)) return "implicit gradient in FP branch";
				if (predicate == "false" || (predicate != "true" && dst.set_cond) || (dst.no_dest && !dst.set_cond) ||
					dst.exp_tex || second.scale || second.src0_prec_mod || second.src1_prec_mod || second.src2_prec_mod ||
					third.use_index_reg || third.perspective_corr)
					return "conditional, indexed or modified FP";
				const u32 dest = dst.dest_reg + (dst.fp16 ? half_base : 0);
				if (!dst.write_mask || (!dst.no_dest && dst.dest_reg >= half_base) || (dst.prec && !(dst.fp16 && dst.prec == RSX_FP_PRECISION_HALF)) ||
					(opcode == RSX_FP_OPCODE_PK2 && (dst.fp16 || dst.saturate)) ||
					(opcode == RSX_FP_OPCODE_UP2 && (first.abs || first.neg || (first.reg_type == RSX_FP_REGISTER_TYPE_TEMP && first.fp16))))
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
					{
						const u32 reg = src.tmp_reg_index + (src.fp16 ? half_base : 0);
						if (src.tmp_reg_index >= half_base || !declared[reg] || (lanes & ~written[reg])) return "undefined FP temporary";
						args[arg] = temp_name(reg);
						break;
					}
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
				if (dst.fp16) value = "float4(half4(" + value + "))";
				if (!dst.no_dest)
				{
					if (predicate != "true")
					{
						if (dst.write_mask & ~written[dest]) return "undefined predicated FP destination";
						value = "select(" + temp_name(dest) + ", " + value + ", " + predicate + ")";
					}
					invalidate_aliases(dest, dst.write_mask);
					write(dest, dst.write_mask, value);
					value = temp_name(dest);
				}
				if (dst.set_cond) write(cc_base + first.cond_mod_reg_index, dst.write_mask, value);
				return {};
			}

			std::string fragment_export(const state& config) const
			{
				const auto color = temp_name(export_reg(config));
				std::string code = kill ? "    if (killed) discard_fragment();\n" : "";
				const auto& alpha = config.alpha;
				if (alpha.enabled)
				{
					std::string value = "alpha_units";
					std::string reference = to_string(alpha.reference) + ".0f";
					if (alpha.round_output)
					{
						code += "    const float4 units = max(floor(fma(as_type<float4>(as_type<uint4>(" + color +
							") & 0xfffff000u), float4(255.0f), float4(0.5f))), float4(0.0f));\n";
						if (export_reg(config) == half_base)
						{
							code += "    h0 = float4(half4(units) / half(255.0f));\n";
							value = "h0.a";
							reference += " / 255.0f";
						}
						else
						{
							code += "    r0 = units / 255.0f;\n";
							value = "units.a";
						}
					}
					else if (alpha.func != rsx::comparison_function::always && alpha.func != rsx::comparison_function::never)
					{
						code += "    const float alpha_units = max(floor(fma(as_type<float>(as_type<uint>(" + color +
							".a) & 0xfffff000u), 255.0f, 0.5f)), 0.0f);\n";
					}
					if (alpha.func == rsx::comparison_function::never) code += "    discard_fragment();\n";
					else if (alpha.func != rsx::comparison_function::always)
						code += "    if (!(" + value + comparisons[static_cast<u32>(alpha.func) - CELL_GCM_NEVER] + reference + ")) discard_fragment();\n";
				}
				return code + "    return Colors{" + color + "};\n}\n";
			}

			std::string source(const state& config) const
			{
				const bool vertex = config.type == stage::vertex;
				std::string code = "#include <metal_stdlib>\nusing namespace metal;\n";
				if (indexed)
					code += R"msl(inline float4 rsx_indexed(constant float4* constants, float address, uint base)
{
    if (!(address >= -2147483648.0f && address < 2147483648.0f)) return float4(0.0f);
    const uint index = (uint(int(address)) + base) & 511u;
    return index < 468u ? constants[index] : float4(0.0f);
}
)msl";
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
					return code + "vertex Varyings rsx_vertex(" + parameters + ")\n{\n    Varyings result;\n" + init + declarations + body +
						"    result.position = result.position * viewport;\n    return result;\n}\n";
				}
				return code + "struct Colors { float4 color [[color(0)]]; };\nfragment Colors rsx_fragment(" + parameters + ")\n{\n" + declarations + body +
					fragment_export(config);
			}

			static u32 export_reg(const state& config)
			{
				return config.fragment_control & CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS ? 0 : half_base;
			}
		};
	}

	translation program::translate() const
	{
		if (m_code.empty()) return {{}, {}, "truncated or unterminated program"};
		const bool vertex = type() == stage::vertex;
		if (m_state.alpha.enabled && (vertex || m_state.alpha.func < rsx::comparison_function::never || m_state.alpha.func > rsx::comparison_function::always))
			return {{}, {}, "invalid alpha test"};
		if (!vertex && (m_state.fragment_control & ~(CELL_GCM_SHADER_CONTROL_32_BITS_EXPORTS | RSX_SHADER_CONTROL_USES_KIL)))
			return {{}, {}, "unsupported fragment control"};

		emitter output;
		if (vertex && std::any_of(m_code.begin(), m_code.end(), [](const instruction& inst) { return D3{inst.words[3]}.index_const != 0; }))
		{
			output.indexed = true;
			for (u32 index = 0; index < vertex_constants; ++index) output.layout.constant_offsets.push_back(index * 16);
		}
		for (const auto& inst : m_code)
		{
			auto error = vertex ? output.vertex(inst.words, m_state) : output.fragment(inst.words, inst.offset, m_state);
			if (!error.empty()) return {{}, {}, error + " at byte " + std::to_string(inst.offset)};
		}
		if (vertex && output.outputs[0] != 15) return {{}, {}, "incomplete position"};
		if (!output.branches.empty()) return {{}, {}, "FP branch beyond END"};
		if (!vertex && output.written[emitter::export_reg(m_state)] != 15) return {{}, {}, "incomplete color 0"};
		output.layout.fragment_outputs = vertex ? 0 : 1;
		return {output.source(m_state), std::move(output.layout), {}};
	}
}
