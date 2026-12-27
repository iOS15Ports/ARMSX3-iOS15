#pragma once

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <span>

namespace mtl::scanout
{
	constexpr std::uint32_t max_dimension = 4096;
	constexpr std::uint32_t max_local_bytes = 0x1000'0000;
	constexpr std::uint32_t max_snapshot_bytes = 32 * 1024 * 1024;

	enum class format : std::uint8_t
	{
		xrgb = 0,
		xbgr = 1,
	};

	struct layout
	{
		std::uint32_t width, height, pitch;
		format color;
		std::uint32_t bytes;

		constexpr bool can_snapshot() const { return bytes && bytes <= max_snapshot_bytes; }
	};

	template <typename DisplayBuffer>
	constexpr layout validate(const DisplayBuffer& buffer, format color, std::uint32_t local_size,
		std::uint32_t frame_width = max_dimension, std::uint32_t frame_height = max_dimension)
	{
		const std::uint32_t width = buffer.width, height = buffer.height, offset = buffer.offset;
		if ((color != format::xrgb && color != format::xbgr) || !width || !height || !frame_width || !frame_height ||
			width > max_dimension || height > max_dimension || frame_width > max_dimension || frame_height > max_dimension ||
			local_size > max_local_bytes || offset % 4 || offset >= local_size)
			return {};

		const std::uint32_t pitch = buffer.pitch ? +buffer.pitch : width * 4;
		if (pitch % 4 || pitch < width * 4 || pitch > max_dimension * 4)
			return {};

		const auto columns = std::min(width, frame_width);
		const auto rows = std::min(height, frame_height);
		const auto bytes = std::uint64_t{rows - 1} * pitch + columns * 4;
		if (bytes > local_size - offset)
			return {};

		return {columns, rows, pitch, color, static_cast<std::uint32_t>(bytes)};
	}

	inline bool copy_bgra(const layout& image, std::span<const std::uint8_t> source, std::span<std::uint8_t> target,
		std::uint32_t width, std::uint32_t height, std::size_t pitch)
	{
		if (!image.bytes || source.size() < image.bytes || !width || !height || width > max_dimension || height > max_dimension ||
			pitch < width * 4 || target.size() / pitch < height)
			return false;

		std::array<std::uint16_t, max_dimension> offsets;
		for (std::uint32_t column = 0; column < width; ++column)
			offsets[column] = static_cast<std::uint16_t>(((2 * column + 1) * image.width / (2 * width)) * 4);

		const auto blue = image.color == format::xrgb ? 3 : 1;
		const auto red = image.color == format::xrgb ? 1 : 3;
		for (std::uint32_t row = 0; row < height; ++row)
		{
			const auto source_row = (2 * row + 1) * image.height / (2 * height);
			const auto* input = source.data() + source_row * image.pitch;
			auto* output = target.data() + row * pitch;
			for (std::uint32_t column = 0; column < width; ++column, output += 4)
			{
				const auto* pixel = input + offsets[column];
				output[0] = pixel[blue];
				output[1] = pixel[2];
				output[2] = pixel[red];
				output[3] = 255;
			}
		}
		return true;
	}
}
